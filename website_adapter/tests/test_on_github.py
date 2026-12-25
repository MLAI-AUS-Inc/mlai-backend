"""Between Connect GitHub and a website: several accounts, a list to choose from, and trips that end elsewhere."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from content_factory.github_webhook import process_github_event
from content_factory.models import OrganizationContentConfig, WrittenArticle
from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation
from integrations.services import github_callback_reasons as github

from .. import access, trips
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
        for number, about in enumerate(({"homepage": "https://www.banksia.example"}, {"files": {"CNAME": "banksia.example"}})):
            with self.subTest(about):
                cache.clear()
                WebsiteJob.objects.all().delete()
                OrganizationContentConfig.objects.all().delete()
                self.github.repositories = self.github.repositories[:2]
                self.github.repository("wattle-labs/www", 70 + number, at="456", **about)
                self.github.repository("wattle-labs/app", 80 + number, at="456")
                self.assertEqual(self.app.connect(self.github, existing_installation=True), "connected")
                self.assertEqual((self.connection.repository_id, self.connection.installation_id), (70 + number, "456"))
                self.assertEqual(self.jobs(), [("connect", "queued")])

    def test_an_account_where_our_app_is_suspended_is_in_nobodys_way(self):
        self.github.suspended.add("456")
        self.github.repository("ada/notes")
        self.github.repository("wattle-labs/www", at="456")
        self.assertEqual(self.app.connect(self.github, existing_installation=True), "connected", "it is the only one there is")
        self.assertEqual(self.connection.github_repo, "ada/notes")

    def test_when_github_goes_away_in_between_they_try_again(self):
        way = self.app.to_github(existing_installation=True)
        with patch("integrations.services.github_callback_reasons.installation_choice", return_value=(None, github.UNAVAILABLE)), \
                patch("website_adapter.access.listed", side_effect=OSError("away")):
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

    def test_the_website_gets_ready_whatever_its_code_is_called(self):
        self.says_yes("wattle-labs/lovable-project-7")
        self.assertEqual((self.app.website()["state"], self.jobs()), ("getting_ready", [("connect", "queued")]))
        self.assertEqual((self.connection.github_repo, self.connection.installation_id), ("wattle-labs/lovable-project-7", "456"))
        self.assertIn(("GET", "https://api.github.com/repos/wattle-labs/lovable-project-7/collaborators/ada-codes/permission"), self.github.asked)

    def test_among_several_it_is_the_one_that_belongs_to_their_address(self):
        self.github.repository("wattle-labs/www", at="456", homepage="https://www.banksia.example")
        self.says_yes("wattle-labs/api", "wattle-labs/notes")
        self.assertEqual((self.connection.github_repo, self.jobs()), ("wattle-labs/www", [("connect", "queued")]))

    def test_a_list_that_does_not_have_it_yet_is_in_nobodys_way(self):
        with patch("website_adapter.access.listed", return_value=[]):
            self.says_yes("wattle-labs/www")
        self.assertEqual((self.connection.github_repo, self.connection.branch), ("wattle-labs/www", "main"), "an event doesn't say which branch, so GitHub is asked")

    def test_what_the_owner_let_in_for_somebody_else_does_not_count(self):
        self.github.repository("wattle-labs/of-a-colleague", at="456", homepage="https://www.banksia.example")
        with self.github:
            process_github_event("installation_repositories", {
                "action": "added", "installation": {"id": 456, "account": self.github.accounts["456"]}, "requester": {"login": "ada-codes"},
                "repositories_added": [{"id": 7, "full_name": self.github.repository("wattle-labs/www", 7, at="456")["full_name"]}]})
        self.assertEqual(self.connection.github_repo, "wattle-labs/www")

    def test_when_it_is_not_clear_she_chooses(self):
        for why, about in (("two of them", {}), ("she may only read it", {"permissions": {"push": False}}), ("GitHub is away", {})):
            with self.subTest(why):
                self.github.repositories, self.github.away = [], why == "GitHub is away"
                self.says_yes("wattle-labs/www", *(["wattle-labs/shop"] if why == "two of them" else []), **about)
                now = self.app.website()
                self.assertEqual((now["state"], now["button"]["does"], self.jobs()), ("not_connected", "choose_repository", []))
                self.assertIn("Where is your website's code", now["words"])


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

    def test_after_their_sign_in_ran_out_only_their_own_account_answers(self):
        self.github.also_in("456", "wattle-labs")
        self.github.repository("ada/site")
        self.github.repository("wattle-labs/secret-plans", at="456")
        self.signed_in(hours=-1)
        self.assertEqual(self.names(), ["ada/site"], "that is all there is")
        self.assertIn("Give MLAI access", self.app.repositories(self.github).json()["words"])
        self.signed_in("456", hours=-1, account_login="wattle-labs", account_type="Organization")
        listed = self.app.repositories(self.github).json()
        self.assertEqual((listed["repositories"], listed["button"]["does"]), (["ada/site"], "sign_in"))
        self.assertNotIn("secret-plans", str(listed), "not everybody in an organisation sees all of it")
        refused = self.app.choose(self.github, "wattle-labs/secret-plans")
        self.assertEqual((refused.status_code, self.jobs()), (409, []))
        self.assertIn("can't see wattle-labs/secret-plans", refused.json()["detail"])
        self.signed_in("456", account_login="wattle-labs", account_type="Organization")
        self.assertEqual(sorted(self.names()), ["ada/site", "wattle-labs/secret-plans"])
        self.github.signed_in = False
        self.assertEqual(self.names(), ["ada/site"], "they took it back on GitHub")

    def test_two_users_on_github_are_one_founder_here(self):
        self.github.also_in("456", "wattle-labs")
        self.github.repository("ada/site")
        self.github.repository("wattle-labs/www", at="456")
        self.signed_in(hours=-1)
        self.signed_in("456", github_user_name="ada-at-work", account_login="wattle-labs")
        self.assertEqual(sorted(self.names()), ["ada/site", "wattle-labs/www"])
        self.assertEqual(self.app.choose(self.github, "wattle-labs/www").status_code, 202)
        self.assertEqual(GitHubInstallation.objects.get(installation_id="456").github_user_name, "ada-at-work")

    def test_nothing_to_choose_from_says_what_to_do(self):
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
        self.assertIn("MLAI may not change the code in ada/mine yet. Accept the new permissions", refused.json()["detail"])
        self.github.may["contents"] = "write"
        for why, says in ((access.NoAccess("GitHub gave no key"), "can't open ada/mine"), (access.Unavailable("GitHub answered 502"), "doesn't answer")):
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
        self.github.repository("ada/site")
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
        self.github.repository("ada/site")
        self.assertEqual(self.app.connect(self.github, existing_installation=True), "connected")
        self.assertEqual(trips.last(self.company.organization), "")

    def test_each_end_has_its_words(self):
        for reason, says, button, other in (
                (github.NO_REPO, "can't see your website's code", "connect", "sign_in"), (github.REPOSITORY_ACCESS, "couldn't open your website's code", "connect", "sign_in"),
                (github.OWNED_ELSEWHERE, "another startup", "choose_repository", "connect"), (github.MULTIPLE_REPOS, "Where is your website's code", "choose_repository", "connect"),
                (github.AUTHORIZATION_FAILED, "didn't finish", "sign_in", "connect"), (github.STARTUP_CHANGED, "didn't finish", "sign_in", "connect"),
                (github.UNAVAILABLE, "didn't answer", "sign_in", "connect"), (github.CANCELLED, "installed already", "connect", "sign_in"),
                (github.CONNECTED, "we get your website ready", "connect", None)):
            with self.subTest(reason):
                trips.ended(self.company.organization, reason)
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
        self.assertIn("can't open ada/site there yet", self.shows()[0])

    def test_choosing_ends_it_too(self):
        self.github.repository("ada/one")
        self.github.repository("ada/two")
        self.app.connect(self.github)
        self.assertEqual(trips.last(self.company.organization), "multiple_repos")
        self.app.choose(self.github, "ada/one")
        self.assertEqual(trips.last(self.company.organization), "")
        self.assertEqual(WebsiteChange.objects.count(), 0)
