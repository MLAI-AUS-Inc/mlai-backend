"""Between Connect GitHub and a website: several accounts, a list to choose from, and trips that end elsewhere."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection as database
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from content_factory.github_webhook import process_github_event
from content_factory.models import OrganizationContentConfig, WrittenArticle
from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation
from integrations.services import github_callback_reasons as github

from .. import access, authority, repositories, trips
from ..connecting import CantConnect
from ..models import WebsiteChange, WebsiteJob
from .support import App, GitHub, founder, startup, website
from .test_connecting import ON, _Founder


@override_settings(**ON)
class SeveralAccounts(_Founder):
    """Ada has MLAI in her own account and in the organisation she works in."""

    def setUp(self):
        super().setUp()
        GitHubInstallation.objects.all().delete()
        self.github = GitHub("ada")
        self.github.also_in("456", "wattle-labs")

    def test_whoever_only_signs_in_can_choose_from_all_of_them(self):
        self.github.repository("ada/notes")
        self.github.repository("wattle-labs/api", at="456")
        self.github.repository("wattle-labs/www", at="456", homepage="https://else.example", pushed_at=timezone.now().isoformat())
        self.assertEqual(self.app.connect(self.github, existing_installation=True), "multiple_repos")
        now = self.app.website()
        self.assertEqual((now["button"]["does"], self.jobs()), ("choose_repository", []))
        listed = self.app.repositories(self.github)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual((sorted(listed.json()["repositories"]), listed.json()["button"]["does"]), (["ada/notes", "wattle-labs/api", "wattle-labs/www"], "connect"))
        self.assertIn("Not in the list?", listed.json()["words"])
        chosen = self.app.choose(self.github, "wattle-labs/www")
        self.assertEqual((chosen.status_code, chosen.json()["state"]), (202, "getting_ready"))
        self.assertEqual((self.connection.github_repo, self.connection.installation_id), ("wattle-labs/www", "456"))

    def test_the_one_that_belongs_to_their_address_is_theirs_in_whichever_account(self):
        self.github.repository("ada/notes")
        self.github.repository("ada/api")
        self.github.site("wattle-labs/www", 70, at="456")
        self.github.repository("wattle-labs/app", 80, at="456")
        self.assertEqual(self.app.connect(self.github, existing_installation=True), "connected")
        self.assertEqual((self.connection.repository_id, self.connection.installation_id), (70, "456"))
        self.assertEqual(self.jobs(), [("connect", "queued")])

    def test_suspended_account_cannot_turn_the_other_project_into_a_unique_match(self):
        self.github.suspended.add("456")
        self.github.site()
        self.github.repository("wattle-labs/www", at="456")
        self.assertEqual(self.app.connect(self.github, existing_installation=True), "repository_access")
        self.assertIsNone(self.connection)
        self.assertEqual(self.jobs(), [])

    def test_when_github_goes_away_in_between_they_try_again(self):
        way = self.app.to_github(existing_installation=True)
        with patch("website_adapter.access.listed", side_effect=access.Unavailable("away")):
            self.assertEqual(self.app.connect(self.github, way=way, existing_installation=True), "unavailable")
        now = self.app.website()
        self.assertEqual((now["button"]["text"], now["button"]["does"], now["other"]["does"]), ("Try again", "sign_in", "connect"))
        self.assertIn("didn't answer", now["words"])


@override_settings(**ON)
class AnOwnerSaysYes(_Founder):
    """Ada works at Wattle Labs. Somebody else there owns their organisation on GitHub, so she can only ask for us."""

    def setUp(self):
        super().setUp()
        GitHubInstallation.objects.all().delete()
        self.github.also_in("456", "wattle-labs")
        self.assertEqual(self.app.connect(self.github, setup_action="request"), "owner_approval_requested")
        now = self.app.website()
        self.assertEqual((now["state"], now["button"], now["other"]["does"]), ("not_connected", None, "connect"))
        self.assertIn("has to approve", now["words"])

    def says_yes(self, *names, **about):
        """GitHub tells us about it, with little more than the names of what we may see."""
        for name in names:
            self.github.repository(name, at="456", **about)
        with self.github:
            return process_github_event("installation", {
                "action": "created", "installation": {"id": 456, "account": self.github.accounts["456"]}, "requester": {"login": "Ada-Codes"},
                "repositories": [{"id": each["id"], "full_name": each["full_name"]} for each in self.github.repositories]})

    def test_new_request_with_no_immutable_scope_stays_manual(self):
        self.says_yes("wattle-labs/lovable-project-7")
        self.assertEqual(self.jobs(), [])
        self.assertFalse(GitHubInstallation.objects.exists())
        self.assertFalse(trips.current(self.company.organization, self.user)["approval"]["automaticPickup"])

    def test_a_late_unscoped_event_can_never_choose_for_the_founder(self):
        self.github.site("wattle-labs/www", at="456")
        self.says_yes("wattle-labs/api", "wattle-labs/notes")
        self.assertIsNone(self.connection)
        self.assertEqual(self.jobs(), [])

    def test_owner_event_without_requester_cannot_mint_personal_registry_entry(self):
        process_github_event("installation", {"action": "created", "installation": {"id": 456},
                                              "repositories": [{"id": 7, "full_name": "wattle-labs/www"}]})
        self.assertFalse(GitHubInstallation.objects.exists())
        self.assertIsNone(self.connection)

    def test_manual_check_only_refreshes_permission_and_never_queues(self):
        self.github.site("wattle-labs/www", at="456")
        GitHubInstallation.objects.create(user=self.user, installation_id="123", github_user_name="ada-codes",
                                          github_user_token_encrypted="of-the-founder")
        org = self.company.organization
        attempt = trips.current(org, self.user)
        with self.github:
            repositories.refresh(org, self.user, attempt["attemptId"], self.company.pk)
        self.assertEqual(trips.last(org, self.user), github.MULTIPLE_REPOS)
        self.assertIsNone(self.connection)
        self.assertEqual(self.jobs(), [])


@override_settings(**ON)
class TheList(_Founder):
    def setUp(self):
        super().setUp()
        self.user = founder("ada", account_login="ada")
        self.company = startup(self.user, "wattle.example", "Wattle")
        self.app, self.github = App(self.user, self.company), GitHub("ada")

    def signed_in(self, installation="123", hours=8, **values):
        GitHubInstallation.objects.update_or_create(user=self.user, installation_id=installation, defaults={
            "github_user_name": "ada", "github_user_token_encrypted": "of-the-founder", "github_token_expires_at": timezone.now() + timedelta(hours=hours), **values})

    def names(self):
        answer = self.app.repositories(self.github)
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()["repositories"]

    def test_the_likeliest_comes_first_and_only_what_they_may_change(self):
        self.signed_in()
        for name, about in (("ada/tools", {}), ("ada/old-site", {"archived": True}), ("ada/theirs", {"permissions": {"push": False, "pull": True}}),
                            ("ada/website", {"homepage": "https://wattle.example"}), ("ada/api", {})):
            self.github.repository(name, **about)
        names = self.names()
        self.assertEqual((names[0], sorted(names)), ("ada/website", ["ada/api", "ada/tools", "ada/website"]))

    def test_more_than_a_hundred(self):
        self.signed_in()
        for number in range(230):
            self.github.repository(f"ada/n{number}")
        self.assertEqual(len(self.names()), 230)
        self.assertEqual(self.app.choose(self.github, "ada/N229").status_code, 202)
        self.assertEqual(self.connection.github_repo, "ada/n229")

    def test_an_expired_grant_exposes_neither_personal_nor_shared_projects(self):
        self.github.also_in("456", "wattle-labs")
        self.github.repository("ada/site")
        self.github.repository("wattle-labs/secret-plans", at="456")
        self.signed_in(hours=-1)
        self.assertEqual(self.names(), [])
        self.assertIn("Sign in", self.app.repositories(self.github).json()["words"])
        self.signed_in("456", hours=-1, account_login="wattle-labs", account_type="Organization")
        listed = self.app.repositories(self.github).json()
        self.assertEqual((listed["repositories"], listed["button"]["does"]), ([], "sign_in"))
        self.assertNotIn("secret-plans", str(listed), "not everybody in an organisation sees all of it")
        refused = self.app.choose(self.github, "wattle-labs/secret-plans")
        self.assertEqual((refused.status_code, self.jobs()), (409, []))
        self.assertNotIn("secret-plans", refused.json()["detail"])
        self.signed_in("456", account_login="wattle-labs", account_type="Organization")
        self.assertEqual(sorted(self.names()), ["ada/site", "wattle-labs/secret-plans"])
        self.github.signed_in = False
        self.assertEqual(self.names(), [], "they took it back on GitHub")

    def test_two_users_on_github_are_not_silently_combined(self):
        self.github.also_in("456", "wattle-labs")
        self.github.repository("ada/site")
        self.github.repository("wattle-labs/www", at="456")
        self.signed_in(hours=-1)
        self.signed_in("456", github_user_name="ada-at-work", account_login="wattle-labs")
        self.assertEqual(self.names(), [], "a token for the wrong GitHub login never authorises a project")
        self.github.login = "ada-at-work"
        self.assertEqual(sorted(self.names()), ["ada/site", "wattle-labs/www"])
        self.assertEqual(self.app.choose(self.github, "wattle-labs/www").status_code, 202)
        self.assertEqual(GitHubInstallation.objects.get(installation_id="456").github_user_name, "ada-at-work")

    def test_nothing_to_choose_from_says_what_to_do(self):
        self.signed_in()
        listed = self.app.repositories(self.github).json()
        self.assertEqual((listed["repositories"], listed["button"]["does"]), ([], "connect"))
        self.assertIn("can't see your website's code on GitHub yet", listed["words"])
        GitHubInstallation.objects.filter(user=self.user).delete()
        self.assertEqual(self.names(), [])
        self.signed_in("456", hours=-1, account_login="wattle-labs")
        listed = self.app.repositories(self.github).json()
        self.assertEqual((listed["repositories"], listed["button"]["text"]), ([], "Sign in to GitHub"))

    def test_while_github_is_away(self):
        self.signed_in()
        self.github.repository("ada/site")
        self.github.away = True
        for answer in (self.app.repositories(self.github), self.app.choose(self.github, "ada/site")):
            self.assertIn("GitHub doesn't answer", answer.json()["detail"])
        self.assertEqual((self.app.repositories(self.github).status_code, self.jobs()), (503, []))

    def test_what_can_not_be_taken_says_why(self):
        self.signed_in()
        self.github.repository("ada/site", 9)
        website(founder("bo"), github_repo="ada/site", repository_id=9)
        self.assertIn("another startup", self.app.choose(self.github, "ada/site").json()["detail"])
        self.github.repository("ada/mine")
        self.github.may["contents"] = "read"
        cache.clear()
        refused = self.app.choose(self.github, "ada/mine")
        self.assertEqual((refused.status_code, refused.json()["state"]), (409, "not_connected"))
        self.assertIn("needs permission", refused.json()["detail"])
        self.github.may["contents"] = "write"
        for why, says in ((access.NoAccess("GitHub gave no key"), "Check that the MLAI app"), (access.Unavailable("GitHub answered 502"), "doesn't answer")):
            with patch("website_adapter.access.key_for", side_effect=why):
                self.assertIn(says, self.app.choose(self.github, "ada/mine").json()["detail"])
        self.assertEqual((self.jobs(), self.connection), ([], None))
        self.assertEqual(self.app.choose(self.github, "ada/mine", folder="apps/web").status_code, 202)
        self.assertEqual((self.connection.github_repo, self.connection.app_root), ("ada/mine", "apps/web"))
        self.assertEqual(self.app.say(repository=["ada/mine"]).status_code, 400)

    def test_a_repository_that_another_startup_left_is_free_again(self):
        self.signed_in()
        self.github.repository("ada/site", 9)
        there = website(founder("bo"), github_repo="ada/site", repository_id=9)
        self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 409)
        WebsiteConnection.objects.filter(pk=there.pk).update(state="disconnected")
        for _ in range(2):
            self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 202)
        self.assertEqual(self.jobs(), [("connect", "queued")])
        OrganizationContentConfig.objects.filter(organization=there.organization).update(website_connection=None)
        OrganizationContentConfig.objects.filter(organization=self.company.organization).update(website_connection=None)
        WebsiteConnection.objects.all().delete()
        article = WrittenArticle.objects.create(organization=there.organization, title="How to pitch", slug="how-to-pitch", publish_status="live")
        self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 409, "from before there were connections, and an article of theirs is in it")
        article.delete()
        self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 202, "only its name is written down there")

    def test_only_the_owner_has_it(self):
        stranger = App(founder("bo"), self.company)
        for answer in (stranger.repositories(self.github), stranger.choose(self.github, "ada/site"),
                       stranger.http.post("/api/v1/my-startup/website/github", {"company_id": str(self.company.pk)}, format="json")):
            self.assertIn(answer.status_code, (403, 404))


@override_settings(**ON)
class Trips(_Founder):
    def setUp(self):
        super().setUp()
        GitHubInstallation.objects.all().delete()

    def shows(self):
        now = self.app.website()
        return now["words"], *(each and (each["text"], each["does"]) for each in (now["button"], now["other"]))

    def test_the_way_back_leads_to_the_website_page_in_every_app(self):
        self.github.site()
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual(self.app.landed, f"https://chat.example/my-startup/website?company_id={self.company.pk}&github=connected")
        for app in ("mobile", "desktop-dev"):
            self.app.connect(self.github, returnTo=app)
            self.assertRegex(self.app.landed, rf"^mlaichat(-dev)?://connections\?company_id={self.company.pk}&provider=github$")

    def test_who_comes_back_by_hand_is_told_what_helps(self):
        words, button, other = self.shows()
        self.assertEqual((button, other), (("Connect GitHub", "connect"), None))
        self.app.to_github()
        words, button, other = self.shows()
        self.assertIn("installed already", words)
        self.assertEqual((button, other), (("Connect GitHub", "connect"), ("Check access", "sign_in")))
        self.github.site()
        self.assertEqual(self.app.connect(self.github, existing_installation=True), "connected")
        self.assertEqual(trips.last(self.company.organization, self.user), "")

    def test_each_end_has_its_words(self):
        for reason, says, button, other in (
                (github.NO_REPO, "can't see your website's code", "connect", "sign_in"), (github.REPOSITORY_ACCESS, "couldn't open your website's code", "connect", "sign_in"),
                (github.OWNED_ELSEWHERE, "another startup", "choose_repository", "connect"), (github.MULTIPLE_REPOS, "Where is your website's code", "choose_repository", "connect"),
                (github.AUTHORIZATION_FAILED, "didn't finish", "sign_in", "connect"), (github.STARTUP_CHANGED, "didn't finish", "sign_in", "connect"),
                (github.UNAVAILABLE, "didn't answer", "sign_in", "connect"), (github.CANCELLED, "cancelled", "connect", "sign_in"),
                (github.CONNECTED, "we get your website ready", "connect", None)):
            with self.subTest(reason):
                visit = trips.start(self.company.organization, self.user, self.company.pk, "s", {}, deliberate=True)
                trips.ended(self.company.organization, reason, user=self.user, company_id=self.company.pk, attempt_id=visit["attempt_id"])
                words, *pressed = self.shows()
                self.assertIn(says, words)
                self.assertEqual([each and each[1] for each in pressed], [button, other])

    def test_a_founder_who_has_been_there_for_another_startup_chooses(self):
        GitHubInstallation.objects.create(user=self.user, installation_id="123", github_user_name="ada-codes")
        self.app.to_github()
        words, button, _ = self.shows()
        self.assertIn("Where is your website's code", words)
        self.assertEqual(button[1], "choose_repository")

    def test_a_website_that_needs_its_access_back_says_what_is_still_missing(self):
        self.connected()
        self.worker.finish(self.worker.claim(), "needs_founder", problem="reconnect_github", again_in=3600)
        words, *pressed = self.shows()
        self.assertNotIn("yet", words)
        self.assertEqual([each[1] for each in pressed], ["reconnect_github", "sign_in"])
        self.github.repositories[0]["at"] = "elsewhere"
        self.assertEqual(self.app.connect(self.github), "no_repo")
        self.assertEqual(trips.last(self.company.organization, self.user), github.NO_REPO)
        self.assertIn("can't open your project yet", self.shows()[0])
        self.assertNotIn("ada/site", self.shows()[0])

    def test_choosing_ends_it_too(self):
        self.github.repository("ada/one")
        self.github.repository("ada/two")
        self.app.connect(self.github)
        self.assertEqual(trips.last(self.company.organization, self.user), "multiple_repos")
        self.app.choose(self.github, "ada/one")
        self.assertEqual(trips.last(self.company.organization, self.user), "")
        self.assertEqual(WebsiteChange.objects.count(), 0)


@override_settings(**ON, WEBSITE_GITHUB_CONNECTION_V1=True)
class ScopedVisits(_Founder):
    def setUp(self):
        super().setUp()
        self.org = self.company.organization

    def start(self, request="one", *, actor=None, **options):
        data = {"version": 1, "requestId": request,
                "expectedTargetRevision": authority.target_revision(self.org), **options}
        return trips.start(self.org, actor or self.user, self.company.pk, "private-session", data, deliberate=True)

    def advance(self, visit, *, callback=False, session="private-session"):
        return trips.advance(self.org, self.user, self.company.pk, session, visit, callback=callback)

    def view(self, actor=None):
        return trips.current(self.org, actor or self.user, self.company.pk)

    def finish(self, visit, reason, **facts):
        return trips.ended(self.org, reason, user=self.user, company_id=self.company.pk, **visit, **facts)

    def test_same_request_renews_only_the_ticket_and_one_callback_can_win(self):
        first = self.start()
        again = self.start()
        self.assertEqual(first["attempt_id"], again["attempt_id"])
        self.assertNotEqual(first["launch_id"], again["launch_id"])
        with self.assertRaises(CantConnect):
            self.start(existing_installation=True)
        with self.assertRaises(CantConnect):
            self.advance(first)
        with self.assertRaises(CantConnect):
            self.advance(again, session="other")
        self.advance(again)
        with self.assertRaises(CantConnect):
            self.advance(again)
        self.advance(again, callback=True)
        cache.clear()
        with self.assertRaises(CantConnect):
            self.advance(again, callback=True)
        self.assertTrue(self.finish(again, github.MULTIPLE_REPOS))
        self.assertFalse(self.finish(again, github.CONNECTED))
        self.assertEqual(self.view()["phase"], "choose_project")
        self.assertNotIn("private-session", str(OrganizationContentConfig.objects.get(organization=self.org).article_system))

    def test_reverse_returns_and_late_same_request_never_supersede_new_visit(self):
        earlier = self.start()
        self.advance(earlier)
        latest = self.start("two", returnIntent={"kind": "articles"})
        with self.assertRaises(CantConnect):
            self.advance(earlier, callback=True)
        with self.assertRaises(CantConnect):
            self.start()
        self.assertFalse(self.finish(earlier, github.CANCELLED))
        self.assertEqual(self.view()["attemptId"], latest["attempt_id"])
        self.assertEqual(self.view()["returnIntent"], {"kind": "articles"})

    def test_article_is_checked_before_leaving_and_again_on_return(self):
        from founder_articles.models import Article

        article = Article.objects.create(organization=self.org, document={"text": "never in the ticket"})
        intent = {"kind": "article", "articleId": str(article.pk)}
        other = Article.objects.create(organization=startup(founder()).organization, document={})
        for invalid in ({"kind": "article", "articleId": str(other.pk)}, {"kind": "article", "articleId": "invalid"},
                        {"kind": "website", "url": "https://elsewhere.example"}, "website", {"kind": "unrecognised"}):
            with self.assertRaises(CantConnect):
                self.start(returnIntent=invalid)
        self.start(returnIntent=intent)
        self.assertEqual(self.view()["returnIntent"], intent)
        article.delete()
        self.assertEqual(self.view()["returnIntent"], {"kind": "website"})

    def test_rollback_rejects_inflight_setup_and_allows_a_local_stop(self):
        launched = self.start()
        self.advance(launched)
        with override_settings(WEBSITE_GITHUB_CONNECTION_V1=False):
            with self.assertRaises(CantConnect):
                self.advance(launched, callback=True)
            with self.assertRaises(CantConnect):
                self.start("restart")
            trips.stop(self.org, self.user, launched["attempt_id"], self.company.pk)
            self.assertEqual(self.view()["phase"], "cancelled")
        self.assertFalse(self.jobs())

    def test_rollback_cannot_reopen_a_protected_site_with_a_legacy_request(self):
        self.connected()
        with override_settings(WEBSITE_GITHUB_CONNECTION_V1=False), self.assertRaises(CantConnect):
            trips.start(self.org, self.user, self.company.pk, "session", {}, deliberate=True)

    def test_worker_configuration_contains_no_attempts_or_return_hints(self):
        from content_factory.article_system import resolve_article_system

        visit = self.start(returnIntent={"kind": "articles"})
        config = OrganizationContentConfig.objects.get(organization=self.org)
        public = resolve_article_system(config)
        self.assertNotIn(trips.KEY, public)
        self.assertNotIn(trips.PENDING, public)
        self.assertNotIn(visit["attempt_id"], str(public))

    def test_membership_cleanup_does_not_create_configuration_or_revive_old_waits(self):
        from integrations.services import github_owner_requests as owners

        trips.cancel_for(self.org, self.user)
        self.assertFalse(OrganizationContentConfig.objects.filter(organization=self.org).exists())
        owners.record_request(organization=self.org, company_id=self.company.pk, user_id=self.user.pk)
        self.start()
        trips.cancel_for(self.org, self.user)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertNotIn(owners.KEY, config.article_system)
        self.assertFalse(self.view())

    def test_actors_cannot_stop_or_finish_each_others_visit(self):
        from founder_tools import membership

        membership.activate_new_company(self.company, self.user)
        other = founder("bo")
        membership.admit(self.company, other, source="creation", actor=self.user)
        first, second = self.start(), self.start(actor=other)
        with self.assertRaises(CantConnect):
            trips.stop(self.org, self.user, second["attempt_id"], self.company.pk)
        self.assertFalse(self.finish(second, github.CONNECTED))
        trips.cancel_for(self.org, self.user)
        self.assertEqual(self.view(), {})
        self.assertFalse(self.finish(first, github.CONNECTED))
        self.assertEqual(self.view(other)["attemptId"], second["attempt_id"])
        trips.cancel_for(self.org)
        self.assertEqual(self.view(other), {})

    def test_expiry_changes_only_unfinished_visits(self):
        future = timezone.now() + timedelta(minutes=6)
        pending = self.start()
        with patch("website_adapter.trips.timezone.now", return_value=future):
            self.assertEqual(self.view()["phase"], "expired")
            with self.assertRaises(CantConnect):
                self.advance(pending)
        for reason in (github.CONNECTED, github.CANCELLED):
            self.assertTrue(self.finish(self.start(reason), reason))
            with patch("website_adapter.trips.timezone.now", return_value=timezone.now() + timedelta(hours=25)):
                self.assertFalse(self.view())

    def test_an_updated_target_keeps_navigation_and_drops_old_identity(self):
        intent = {"kind": "articles"}
        self.assertTrue(self.finish(self.start(returnIntent=intent), github.MULTIPLE_REPOS, login="old", githubUserId="41"))
        self.org.domain = "somewhere-else.example"
        self.org.save(update_fields=["domain"])
        current = self.view()
        self.assertEqual((current["phase"], current["callbackReason"]), ("superseded", "startup_changed"))
        self.assertEqual(current["returnIntent"], intent)
        self.assertNotIn("login", current)
        self.assertNotIn("githubUserId", current)
        with self.assertRaises(CantConnect):
            trips.require(self.org, self.user, current["attemptId"], self.company.pk)

    def test_candidate_bound_to_immutable_project_actor_attempt_and_target(self):
        GitHubInstallation.objects.filter(user=self.user).update(github_user_token_encrypted="of-the-founder")
        project = self.github.repository("ada/site")
        with self.github:
            item = repositories.read(self.org, self.user, github=True, company_id=self.company.pk)["inventory"]["items"][0]
            args = {"candidate_id": item["candidateId"], "company_id": self.company.pk,
                    "expected_revision": authority.target_revision(self.org)}
            for key, change in (("id", 421), ("default_branch", "new-branch"), ("full_name", "ada/renamed")):
                original = project[key]
                project[key] = change
                with self.assertRaises(CantConnect):
                    repositories.choose(self.org, self.user, **args)
                project[key] = original
            self.assertFalse(self.jobs())
            repositories.choose(self.org, self.user, **args)
            self.assertEqual(self.connection.repository_id, project["id"])
            self.assertEqual(self.jobs(), [("connect", "queued")])
            with self.assertRaises(CantConnect):
                repositories.choose(self.org, self.user, **args)

    def test_connected_can_deliberately_switch_but_a_cancelled_visit_cannot(self):
        self.connected()
        self.github.repository("ada/another")
        with self.github, patch("website_adapter.repositories.take") as save:
            def choose_second():
                items = repositories.read(self.org, self.user, github=True, company_id=self.company.pk)["inventory"]["items"]
                candidate = next(item for item in items if item["fullName"] == "ada/another")
                repositories.choose(self.org, self.user, candidate_id=candidate["candidateId"], company_id=self.company.pk,
                                    attempt_id=self.view()["attemptId"], expected_revision=authority.target_revision(self.org))

            choose_second()
            self.assertEqual(save.call_args.kwargs["attempt_id"], "")
            self.assertTrue(self.finish(self.start(), github.CANCELLED))
            with self.assertRaises(CantConnect):
                choose_second()
            self.assertEqual(save.call_count, 1)


    def test_grant_replaced_during_provider_check_prevents_selecting_that_project(self):
        GitHubInstallation.objects.filter(user=self.user).update(github_user_token_encrypted="of-the-founder")
        self.github.repository("ada/site")

        def revoke(*args, **kwargs):
            GitHubInstallation.objects.filter(user=self.user).delete()
            return access.Key("temporary-read", 3600)

        with self.github:
            item = repositories.read(self.org, self.user, github=True, company_id=self.company.pk)["inventory"]["items"][0]
            with patch.object(access, "key_for", side_effect=revoke), self.assertRaises(CantConnect):
                repositories.choose(self.org, self.user, candidate_id=item["candidateId"], company_id=self.company.pk,
                                    expected_revision=authority.target_revision(self.org))
        self.assertFalse(WebsiteConnection.objects.exists())
        self.assertFalse(self.jobs())

    def test_explicit_refresh_during_oauth_final_read_ends_automatic_selection(self):
        self.github.site()

        def manually_checked(*args, **kwargs):
            visit = self.view()
            repositories.refresh(self.org, self.user, visit["attemptId"], self.company.pk)
            return access.Key("temporary-read", 3600)

        with patch.object(access, "key_for", side_effect=manually_checked):
            self.assertEqual(self.app.connect(self.github), github.STARTUP_CHANGED)
        self.assertEqual(self.view()["phase"], "choose_project")
        self.assertFalse(self.connection)
        self.assertFalse(self.jobs())


@override_settings(**ON, WEBSITE_GITHUB_CONNECTION_V1=True)
class VisitRace(TransactionTestCase):
    """The last provider request may finish on another device after a new visit starts."""

    def test_new_visit_wins_while_a_picker_with_no_open_attempt_is_checking_access(self):
        cache.clear()
        self.addCleanup(cache.clear)
        user = founder()
        company = startup(user, "banksia.example")
        org = company.organization
        GitHubInstallation.objects.filter(user=user).update(github_user_token_encrypted="of-the-founder")
        provider = GitHub()
        provider.repository("ada/site")
        checked, resume = Event(), Event()

        def pending(*args, **kwargs):
            checked.set()
            self.assertTrue(resume.wait(20))
            return access.Key("temporary-read", 3600)

        def bind(item, revision):
            try:
                repositories.choose(org, user, candidate_id=item["candidateId"], company_id=company.pk,
                                    expected_revision=revision)
            finally:
                database.close()

        with provider, patch.object(access, "key_for", side_effect=pending), ThreadPoolExecutor(max_workers=1) as threads:
            item = repositories.read(org, user, github=True, company_id=company.pk)["inventory"]["items"][0]
            old = threads.submit(bind, item, authority.target_revision(org))
            try:
                self.assertTrue(checked.wait(20))
                latest = trips.start(org, user, company.pk, "new-session", {}, deliberate=True)
            finally:
                resume.set()
            with self.assertRaises(CantConnect):
                old.result(timeout=20)
        self.assertEqual(trips.current(org, user, company.pk)["attemptId"], latest["attempt_id"])
        self.assertFalse(WebsiteConnection.objects.exists())
        self.assertFalse(WebsiteJob.objects.exists())
