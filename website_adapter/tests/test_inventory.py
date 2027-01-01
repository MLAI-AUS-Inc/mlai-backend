"""Synthetic API transcripts for current, complete and incomplete GitHub access."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from integrations.models import GitHubInstallation
from integrations.services import github_app, github_connections
from .. import access, back_from_github, inventory, repositories
from .support import GitHub, founder


def reply(items, status=200, **headers):
    return SimpleNamespace(status_code=status, headers=headers, json=lambda: items)


def installation(key, account, **extra):
    return {"id": key, "account": {"login": account},
            "permissions": {"contents": "write", "pull_requests": "write"}, **extra}


def repo(key, account="mine", **extra):
    return {"id": key, "full_name": f"{account}/site{key}", "permissions": {"push": True},
            "homepage": None, "default_branch": "main", **extra}


def grants(*accounts):
    return [reply({"id": 34, "login": "founder"}), reply({"installations": list(accounts), "total_count": len(accounts)})]


def listed(*items, count=None, **headers):
    return reply({"repositories": list(items), "total_count": len(items) if count is None else count}, **headers)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class InventoryTests(SimpleTestCase):
    def setUp(self):
        self.account = installation(100, "mine")
        self.organization = SimpleNamespace(pk=2, name="Studio", domain="startup.test")
        self.user = SimpleNamespace(pk=7)
        self.config = SimpleNamespace(organization=self.organization, website_connection=None)
        self.enterContext(patch("website_adapter.authority.public_url", return_value="https://startup.test/shop"))
        self.enterContext(patch("website_adapter.authority.target_revision", return_value="t0"))
        self.enterContext(patch("website_adapter.authority.require_manager"))
        self.attempt = {"attemptId": "start", "targetRevision": "t0", "companyId": "c", "deliberate": True}

    def test_explicit_and_code_only_read_the_same_two_pages_and_never_follow_external_links(self):
        page_one = listed(repo(1), count=2, Link='<https://external.test/steal>; rel="next"')
        page_two = listed(repo(2, homepage="https://startup.test/shop", has_pages=True), count=2)
        for selected in ("", "100"):
            with self.subTest(selected=selected), patch("integrations.http_client.request",
                    side_effect=[*grants(self.account), page_one, page_two]) as get:
                found = inventory.resolve("synthetic", installation_id=selected)
                self.assertTrue(found.complete)
                self.assertEqual([r["id"] for r in found.repositories], [1, 2])
                self.assertTrue(all(c.args[1].startswith("https://api.github.com/") and c.kwargs["allow_redirects"] is False
                                    for c in get.call_args_list))
                self.assertEqual(get.call_args.kwargs["params"]["page"], 2)
                with patch("website_adapter.likely.hosted_at", return_value=True):
                    self.assertEqual(back_from_github.automatic(self.config, self.user, found,
                                     attempt=self.attempt, installation_id=selected)["id"], 2)

    def test_later_provider_failure_count_change_duplicate_and_truncation_never_mean_no_projects(self):
        first = listed(repo(1), count=2)
        for pages in ([first, reply({}, status=502)], [first, listed(repo(2), count=3)],
                      [first, listed(repo(1), count=2)], [listed(repo(1), count=1001)],
                      [first, listed(count=2)], [listed(repo(1), Link='<https://example.test>; rel="next"')],
                      [listed(repo(True))], [reply({"repositories": None})],
                      [listed(repo(1, default_branch={"token": "private"}))],
                      [listed(repo(1, full_name="mine/.."))]):
            with self.subTest(pages=pages), patch("integrations.http_client.request", side_effect=[*grants(self.account), *pages]):
                found = inventory.resolve("synthetic")
            self.assertFalse(found.complete)
            self.assertEqual(found.outcome, "unavailable")
            with patch("website_adapter.repositories.take") as take:
                self.assertEqual(back_from_github.came_back(self.config, self.user, found, attempt=self.attempt), "unavailable")
                take.assert_not_called()

    def test_wrong_installation_id_never_fetches_a_forged_path(self):
        with patch("integrations.http_client.request", side_effect=grants(self.account)) as get:
            found = inventory.resolve("synthetic", installation_id="999")
        self.assertEqual(get.call_count, 2)
        self.assertEqual((found.repositories, found.installations), ([], {}))
        self.assertEqual(found.outcome, "repository_access")

    def test_wrong_login_or_permanent_id_never_lists_another_users_projects(self):
        for expected in ({"expected_login": "other"}, {"expected_id": "35"}):
            with patch("integrations.http_client.request", side_effect=grants(self.account)) as get:
                found = inventory.resolve("synthetic", **expected)
            self.assertEqual(get.call_count, 1)
            self.assertEqual(found.repositories, [])
            self.assertEqual(found.issues, {"sign_in"})

    def test_suspended_and_permission_limited_accounts_do_not_reveal_their_names(self):
        for blocked, code in (({"suspended_at": "now"}, "suspended"), ({"permissions": {"contents": "read"}}, "app_permissions")):
            with patch("integrations.http_client.request",
                       side_effect=[*grants(self.account, installation(200, "private-owner", **blocked)), listed(repo(1))]):
                found = inventory.resolve("synthetic")
            self.assertEqual(found.issues, {code})
            self.assertFalse(found.complete)
            with patch("website_adapter.inventory.saved", return_value=found), patch("website_adapter.trips.current", return_value={}):
                data = repositories.read(self.organization, self.user, company_id="c", github=True)
            self.assertNotIn("private-owner", str(data))
            self.assertEqual(data["repositories"], [])
            self.assertFalse(data["inventory"]["items"][0]["eligible"])

    def test_read_only_scanner_uses_current_pull_rights_without_website_permissions(self):
        account = installation(100, "mine", permissions={"contents": "read"})
        transcript = [*grants(account), listed(repo(1, permissions={"pull": True}), repo(2, permissions={}))]
        with patch("integrations.http_client.request", side_effect=transcript):
            self.assertEqual(inventory.resolve("synthetic", read_only=True).repositories[0]["id"], 1)
        with patch("integrations.http_client.request", side_effect=transcript):
            self.assertEqual(inventory.resolve("synthetic").repositories, [])

    def test_distinguishes_lost_grant_restriction_rate_limit_and_outage(self):
        for failure, issue in ((reply({}, 401), "sign_in"), (reply({}, 403), "restricted"),
                               (reply({}, 403, **{"X-RateLimit-Remaining": "0"}), "unavailable"),
                               (reply({}, 429), "unavailable"), (reply({}, 502), "unavailable")):
            with patch("integrations.http_client.request", side_effect=[*grants(self.account), failure]):
                found = inventory.resolve("synthetic")
            self.assertEqual(found.issues, {issue})
            self.assertFalse(found.complete)
            self.assertEqual(found.repositories, [])

    def test_cross_account_collision_or_transfer_invalidates_the_whole_read(self):
        with patch("integrations.http_client.request", side_effect=[
                *grants(self.account, installation(201, "work")), listed(repo(1)), listed(repo(1, "work"))]):
            found = inventory.resolve("synthetic")
        self.assertFalse(found.complete)
        self.assertFalse(found.repositories)

    def test_automatic_match_requires_deliberate_setup_and_support_beyond_name(self):
        with patch("integrations.http_client.request", side_effect=[*grants(self.account), listed(repo(1))]):
            found = inventory.resolve("synthetic")
        self.assertIsNone(back_from_github.automatic(self.config, self.user, found, attempt=self.attempt))
        found.repositories[0]["homepage"] = "https://startup.test/studio"
        self.assertIsNone(back_from_github.automatic(self.config, self.user, found, attempt=self.attempt))
        found.repositories[0]["homepage"] = "https://startup.test/shop"
        with patch("website_adapter.likely.hosted_at", return_value=True):
            self.assertIsNone(back_from_github.automatic(self.config, self.user, found, attempt={"deliberate": False}))
            found.repositories.append({**found.repositories[0], "id": 2})
            self.assertIsNone(back_from_github.automatic(self.config, self.user, found, attempt=self.attempt))

    def test_candidate_handles_change_across_every_material_boundary(self):
        row = {**repo(1), "installationId": "100", "githubUserId": "34"}
        def candidate(user=self.user, company="c", attempt=self.attempt, revision="t0", **changes):
            return repositories._candidate_id(self.organization, user, company, attempt, {**row, **changes}, revision)
        baseline = candidate()
        for other in (candidate(user=SimpleNamespace(pk=8)), candidate(company="d"), candidate(id=2),
                      candidate(attempt={"attemptId": "another"}), candidate(revision="t1"),
                      candidate(installationId="200"), candidate(githubUserId="35"),
                      candidate(default_branch="new"), candidate(full_name="new-owner/project")):
            self.assertNotEqual(other, baseline)

    def test_security_credential_is_single_project_contents_read_only(self):
        with patch.object(github_app, "github_app_jwt_headers", return_value={}), patch(
                "integrations.http_client.post", return_value=reply({"permissions": {"contents": "read"}, "token": "fake"}, 201)) as post:
            github_app.create_installation_access_token(installation_id="100", repository="mine/site", repository_id=17,
                                                         permission_mode="read", contents_only=True)
            self.assertEqual(post.call_args.kwargs["json"], {"permissions": {"contents": "read"}, "repository_ids": [17]})
            for extra in ({"permissions": {"contents": "write"}}, {"repositories": [{"id": 9}]},
                          {"repositories": [{"id": 17}, {"id": 9}]}):
                post.return_value = reply({"permissions": {"contents": "read"}, "token": "fake", **extra}, 201)
                with self.assertRaises(github_app.GitHubAppTokenError):
                    github_app.create_installation_access_token(installation_id="100", repository="mine/site", repository_id=17,
                                                                 permission_mode="read", contents_only=True)

    def test_switch_during_inventory_read_cannot_return_previous_account(self):
        first = {"attemptId": "old", "githubUserId": "42", "login": "former"}
        next_one = {"attemptId": "next", "githubUserId": "57", "login": "new"}
        with patch("website_adapter.inventory.saved", return_value=inventory.Inventory()), \
             patch("website_adapter.trips.current", side_effect=[first, next_one]):
            with self.assertRaises(repositories.CantConnect):
                repositories.read(self.organization, self.user, github=True, company_id="c")

    def test_concurrent_callbacks_lock_the_shared_registry_in_stable_order(self):
        orders = []
        for ids in (("3", "203", "12"), ("12", "3", "203")):
            found = inventory.Inventory(login="owner", installations={key: {"login": "mine"} for key in ids})
            with patch("website_adapter.repositories.upsert_github_installation") as save:
                repositories.keep(self.user, found, user_token="synthetic")
            orders.append([call.kwargs["installation_id"] for call in save.call_args_list])
        self.assertEqual(orders[0], orders[1])


class SignedIn(TestCase):
    """A sign-in at GitHub lasts eight hours. What renews it works once, for six months."""

    def setUp(self):
        self.user, self.github = founder(), GitHub()
        self.github.also_in("124", "work")
        GitHubInstallation.objects.all().delete()
        for number, login in (("123", "ada"), ("124", "work")):
            self.row(number, login)

    def row(self, number, login, name="ada-codes", renew="again-0", **about):
        return GitHubInstallation.objects.create(
            user=self.user, installation_id=number, account_login=login, github_user_name=name, github_user_token_encrypted="ended",
            github_refresh_token_encrypted=renew, github_token_expires_at=timezone.now() - timedelta(hours=1), **about)

    def test_one_sign_in_stands_in_several_rows_and_is_renewed_in_all_of_them(self):
        other = self.row("125", "elsewhere", name="ada-at-work", renew="of-another-sign-in")
        with self.github:
            self.assertEqual(inventory.saved(self.user, expected_login="Ada-Codes").login, "ada-codes")
            self.assertEqual(inventory.saved(self.user, expected_login="ada-codes").login, "ada-codes")
        self.assertEqual(self.github.renewals, 1)
        mine = GitHubInstallation.objects.filter(github_user_name="ada-codes")
        self.assertEqual({(row.github_user_token_encrypted, row.github_refresh_token_encrypted) for row in mine}, {("of-the-founder", "again-1")})
        self.assertTrue(all(row.github_token_expires_at > timezone.now() + timedelta(hours=7) for row in mine))
        other.refresh_from_db()
        self.assertEqual((other.github_user_token_encrypted, other.github_refresh_token_encrypted), ("ended", "of-another-sign-in"))

    def test_who_comes_second_finds_the_new_one(self):
        """Two of their tabs ask at once. The second still holds the row from before, and the token in it is spent."""
        before = GitHubInstallation.objects.get(installation_id="123")
        with self.github:
            self.assertEqual(inventory.renewed(before).github_user_token_encrypted, "of-the-founder")
            self.assertEqual(inventory.renewed(before).github_user_token_encrypted, "of-the-founder")
        self.assertEqual(self.github.renewals, 1)

    def test_github_decides_that_a_sign_in_is_over(self):
        self.github.renewals = 5
        with self.github:
            self.assertEqual(inventory.saved(self.user).issues, {"sign_in"})
            asked = len(self.github.asked)
            self.assertEqual(inventory.saved(self.user).issues, {"sign_in"})
        self.assertEqual(len(self.github.asked), asked, "it isn't asked again with a token that it refused")
        self.assertIsNone(inventory.current_grant(self.user, ""))

    def test_an_outage_or_a_fault_of_ours_costs_nobody_their_sign_in(self):
        self.github.away = True
        with self.github:
            self.assertEqual(inventory.saved(self.user).issues, {"unavailable"})
        for body in ({"error": "incorrect_client_credentials"}, {"access_token": "", "refresh_token": "x"}, []):
            with self.subTest(body), patch("integrations.http_client.request", return_value=SimpleNamespace(
                    status_code=200, json=lambda body=body: body, raise_for_status=lambda: None)):
                with self.assertRaises(access.Unavailable):
                    inventory.renewed(GitHubInstallation.objects.get(installation_id="123"))
        self.assertEqual(set(GitHubInstallation.objects.values_list("installation_id", flat=True)), {"123", "124"})
        self.assertEqual({row.github_refresh_token_encrypted for row in GitHubInstallation.objects.all()}, {"again-0"})
        self.github.away = False
        with self.github:
            self.assertEqual(inventory.saved(self.user).login, "ada-codes")

    def test_it_asks_github_as_its_documents_say(self):
        answer = SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                 json=lambda: {"access_token": "new", "refresh_token": "next", "expires_in": 28800})
        with patch("integrations.http_client.request", return_value=answer) as asked:
            self.assertEqual(github_connections.renew("spent")["user_token"], "new")
        self.assertEqual(asked.call_args.args, ("POST", "https://github.com/login/oauth/access_token"))
        said = asked.call_args.kwargs["data"]
        self.assertEqual((said["grant_type"], said["refresh_token"], "code" in said), ("refresh_token", "spent", False))
