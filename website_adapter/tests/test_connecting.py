"""A founder connects GitHub and presses nothing else. What they say after that, and what GitHub says, comes here too."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from integrations.models import GitHubInstallation

from .. import connecting, heard_from_github, is_ready, queue
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import KEY, App, GitHub, Worker, change, founder, startup, website

ON = {"ROO_API_KEY": KEY, "COMMUNITY_CHAT_FRONTEND_URL": "https://chat.example",
      "CONTENT_FACTORY_FRONTEND_URL": "https://chat.example", "GITHUB_OAUTH_CLIENT_ID": "for-tests", "GITHUB_OAUTH_CLIENT_SECRET": "for-tests",
      "GITHUB_APP_ID": "1", "GITHUB_APP_PRIVATE_KEY": "for-tests", "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED": True}
PICTURES = [{"page": page, "width": width, "address": f"website-adapter/x/{number}.jpg"}
            for number, (page, width) in enumerate((("/blog", "computer"), ("/blog/first", "phone"), ("/", "computer")))]
FOUND = {"address": "https://www.banksia.example", "host": "netlify", "articles_at": "/blog", "build": {"folder": "apps/web"}}


class _Founder(TestCase):
    """Ada, who has a startup at banksia.example."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = founder()
        self.company = startup(self.user, "banksia.example", "Banksia")
        self.app, self.worker, self.github = App(self.user, self.company), Worker(), GitHub()

    @property
    def connection(self):
        return OrganizationContentConfig.objects.get(organization=self.company.organization).website_connection

    @property
    def setup(self):
        return WebsiteSetup.objects.get(connection=self.connection)

    def jobs(self, *names):
        return list(WebsiteJob.objects.order_by("created_at").values_list(*names or ("kind", "state")))

    def connected(self, name="ada/site"):
        """Through GitHub, with one repository there."""
        self.github.repository(name)
        self.assertEqual(self.app.connect(self.github), "connected")
        return self.connection

    def made_ready(self, **answer):
        """The worker does its part."""
        job = self.worker.claim("connect")
        said = {"setup": {"facts": FOUND, "method": {"format": "mlai-method-1"}, "prepared_commit": "c0"}, "changes": [change("setup")],
                "result": {"address": FOUND["address"], "articles_at": "/blog", "had_articles": False, "changes_code": True, "pictures": PICTURES}, **answer}
        self.assertEqual(self.worker.finish(job, "done", **said).status_code, 200)
        return job


@override_settings(**ON)
class FromGitHub(_Founder):
    def test_a_founder_connects_github_and_their_website_gets_ready(self):
        GitHubInstallation.objects.all().delete()           # They have never been there.
        now = self.app.website()
        self.assertEqual((now["newPath"], now["state"], now["button"]["does"], now["website"]), (True, "not_connected", "connect", None))

        self.github.repository("ada/site", 77, default_branch="trunk")
        self.assertEqual(self.app.connect(self.github), "connected")
        connection = self.connection
        self.assertEqual((connection.repository_id, connection.github_repo, connection.branch, connection.installation_id, connection.state),
                         (77, "ada/site", "trunk", "123", "connected"))
        job, = WebsiteJob.objects.all()
        self.assertEqual((job.kind, job.state, job.asked_by, job.request["pressed"]["by"]), ("connect", "queued", self.user, self.user.pk))
        now = self.app.website()
        self.assertEqual((now["state"], now["button"]["text"], now["button"]["busy"], now["found"]), ("getting_ready", "Starting…", True, None))

        job = self.worker.claim("connect")
        self.assertEqual((job["website"]["repository"], job["website"]["branch"], job["website"]["address"], job["author"]["login"]),
                         ("ada/site", "trunk", "https://banksia.example", "ada-codes"))
        self.worker.beat(job, step="Making a place for your articles")
        self.assertEqual([self.app.website()["button"][name] for name in ("text", "step")], ["Getting it ready…", "Making a place for your articles"])
        self.assertFalse(is_ready(self.connection))
        self.worker.finish(job, "done", changes=[change("setup")], setup={"facts": FOUND, "method": {"format": "mlai-method-1"}},
                           result={"address": FOUND["address"], "articles_at": "/blog", "changes_code": True, "pictures": PICTURES})
        self.assertTrue(is_ready(self.connection))
        with patch("core.firebase_utils.create_signed_read_url", side_effect=lambda address, expires_in: f"https://signed.test/{address}"):
            now = self.app.website()
        self.assertEqual((now["state"], now["title"], now["button"]["does"], now["other"]), ("ready", "Your website is ready for articles", "articles", None))
        self.assertIn("together with your first article", now["words"])
        self.assertEqual(now["website"], {"address": "banksia.example", "link": "https://www.banksia.example", "repository": "ada/site", "branch": "trunk",
                                          "folder": "apps/web", "host": "Netlify"})
        self.assertEqual(now["found"]["articlesAt"], "banksia.example/blog")
        self.assertEqual([(each["text"], each["width"]) for each in now["found"]["pictures"]],
                         [("Your articles page", "computer"), ("How an article looks", "phone"), ("Your home page", "computer")])
        self.assertEqual(self.jobs(), [("connect", "done")], "nothing else was asked of anybody")

    def test_nobody_waits_for_github_to_see_a_page(self):
        """Every page of My startup begins with what we know about the startup."""
        self.connected()

        def asked():
            cache.clear()
            before = len(self.github.asked)
            with self.github:
                answer = self.app.http.get("/api/v1/my-startup/vibe-marketing/bootstrap", {"company_id": str(self.company.pk), "detail": "summary"})
            self.assertEqual(answer.status_code, 200, answer.content)
            return self.github.asked[before:]

        self.assertEqual(asked(), [])
        WebsiteSetup.objects.all().delete()
        self.assertEqual(asked(), [], "nor with a website from before")

    def test_while_others_come_first_they_read_how_long_that_takes(self):
        self.connected()
        now, minutes = timezone.now(), lambda number: timezone.now() - timedelta(minutes=number)

        def reads(after=2, **about):
            WebsiteJob.objects.filter(asked_by=self.user).update(created_at=minutes(after), updated_at=minutes(after), **about)
            shown = self.app.website()
            return shown["button"]["text"], shown["words"]

        def other(number, state, asked, **about):
            job = WebsiteJob.objects.create(connection=website(repository_id=number, github_repo=f"bo/{number}", ready=False), kind="connect", state=state,
                                            worker=f"worker-{number}" if state == "working" else "", **about)
            WebsiteJob.objects.filter(pk=job.pk).update(created_at=minutes(asked))

        self.assertIn("up to half an hour", reads()[1], "nobody is at work, so it begins at any moment")
        other(1, "working", 9, lease_until=now + queue.LEASE)
        self.assertEqual((reads()[0], reads(after=0)[0]), ("Waiting for its turn…", "Starting…"), "a free worker takes it within seconds")
        self.assertIn("begin with yours in about 10 minutes", reads()[1])
        other(2, "working", 8, lease_until=now + queue.LEASE)
        self.assertIn("in about 5 minutes", reads()[1])
        WebsiteJob.objects.filter(worker="worker-2").update(state="done")
        self.assertIn("in about 5 minutes", reads()[1], "it just ended one, and takes the next in a moment")
        WebsiteJob.objects.filter(worker="worker-2").update(state="working")
        for number, asked in ((3, 7), (4, 6), (5, 5), (6, 1)):
            other(number, "queued", asked)
        self.assertIn("in about 20 minutes", reads()[1], "three are before it, and one came later")
        self.assertIn("in about 5 minutes", reads(after=30)[1], "it came first, and still waits for one of them to end")
        WebsiteJob.objects.filter(state="working").update(lease_until=minutes(1))
        self.assertIn("up to half an hour", reads()[1], "their workers are gone")
        self.assertIn("longer than usual", reads(after=30)[1])

    def test_the_repository_that_belongs_to_their_address_is_theirs(self):
        site = "https://www.{0}.example"
        for number, (why, theirs, *others) in enumerate((
                ("its name", ("ada/{0}", {}), ("ada/api", {})),
                ("the website it has on GitHub", ("ada/site", {"homepage": site}), ("ada/api", {}), ("ada/other", {"homepage": "https://else.example"})),
                ("the settings for its host", ("ada/web", {"files": {"CNAME": "www.{0}.example"}}), ("ada/api", {"files": {"package.json": "{{}}"}})),
                ("the only one that isn't put away", ("ada/new", {}), ("ada/{0}", {"archived": True})),
                ("the only one they may write to", ("ada/mine", {}), ("ada/{0}", {"permissions": {"push": False}})))):
            with self.subTest(why):
                user, word = founder(), f"wattle{number}"
                self.company, github = startup(user, f"{word}.example"), GitHub()
                for name, about in (*others, theirs):
                    github.repository(f"{name.format(word)}-{number}" if name != "ada/{0}" else name.format(word), 100 * number + len(github.repositories), **_filled(about, word))
                self.assertEqual(App(user, self.company).connect(github), "connected")
                self.assertEqual(self.connection.repository_id, github.repositories[-1]["id"])
                self.assertEqual(WebsiteJob.objects.filter(connection=self.connection, kind="connect").count(), 1)

    def test_the_repository_named_like_the_first_word_of_their_address_is_theirs(self):
        for number, address in enumerate(("wattle{0}.vercel.app", "wattle{0}.com.au", "wattle-{0}.pages.dev")):
            with self.subTest(address):
                user = founder()
                self.company, github = startup(user, address.format(number), "Something else"), GitHub()
                for name in ("api", f"wattle{number}-app", f"Wattle{number}"):
                    github.repository(f"ada/{name}", 100 * number + len(github.repositories) + 1)
                self.assertEqual(App(user, self.company).connect(github), "connected")
                self.assertEqual(self.connection.github_repo, f"ada/Wattle{number}")
        self.company = startup(self.user, "getwattle.example", "Wattle")
        for name in ("wattle", "wattle-site"):
            self.github.repository(f"ada/{name}")
        self.assertEqual(App(self.user, self.company).connect(self.github), "multiple_repos", "the name of the startup alone is not enough")

    def test_when_nothing_says_which_one_they_choose_once(self):
        self.github.repository("ada/one")
        self.github.repository("ada/two")
        self.assertEqual(self.app.connect(self.github), "multiple_repos")
        now = self.app.website()
        self.assertEqual((self.jobs(), now["state"], now["button"]["does"], now["other"]["does"]), ([], "not_connected", "choose_repository", "connect"))
        self.assertIn("Where is your website's code", now["words"], "also when they come back tomorrow")
        answer = self.app.choose(self.github, "ada/two")
        self.assertEqual((answer.status_code, answer.json()["state"], answer.json()["website"]["repository"]), (202, "getting_ready", "ada/two"))
        self.assertEqual((self.connection.github_repo, self.jobs()), ("ada/two", [("connect", "queued")]))

    def test_without_a_website_among_them_nothing_starts(self):
        self.github.repository("ada/lib", permissions={"push": False})
        self.assertEqual(self.app.connect(self.github), "no_repo")
        taken = GitHub()
        taken.repository("ada/site")
        website(founder(), github_repo="ada/site", repository_id=1000)
        self.assertEqual(self.app.connect(taken), "owned_elsewhere")
        self.assertEqual((WebsiteJob.objects.count(), self.app.website()["state"]), (0, "not_connected"))

    def test_who_let_us_in_before_only_signs_in(self):
        self.github.repository("ada/site")
        self.assertEqual(self.app.connect(self.github, existing_installation=True), "connected")
        self.assertEqual(self.jobs(), [("connect", "queued")])

    def test_coming_back_twice_asks_once(self):
        self.connected()
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual(self.jobs(), [("connect", "queued")])
        self.made_ready()
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual((self.jobs(), self.app.website()["state"]), ([("connect", "done")], "ready"), "a website that is ready stays ready")


@override_settings(**ON)
class LaterOn(_Founder):
    """What a founder does after the first time."""

    def refused(self, **said):
        """What a press says that changes nothing."""
        before = self.jobs("kind", "state", "request"), WebsiteConnection.objects.values().get(), WebsiteSetup.objects.values("facts", "method_version").get()
        answer = self.app.say(**said)
        self.assertEqual((self.jobs("kind", "state", "request"), WebsiteConnection.objects.values().get(), WebsiteSetup.objects.values("facts", "method_version").get()), before)
        return answer.status_code, answer.json()["detail"]

    def test_they_choose_one_of_several_websites(self):
        self.connected()
        job = self.worker.claim()
        self.worker.finish(job, "needs_founder", problem="choose_website", result={"choices": ["apps/web", ""]}, setup={"facts": {"host": "vercel"}})
        now = self.app.website()
        self.assertEqual((now["state"], [each["folder"] for each in now["choices"]], now["button"]), ("needs_you", ["apps/web", ""], None))
        self.assertEqual(now["choices"][1]["text"], "The top folder")
        for folder in ("", "/apps/web/"):
            now = self.app.say(folder=folder)
            self.assertEqual((now.status_code, now.json()["state"], now.json()["choices"]), (202, "getting_ready", []))
            job = self.worker.claim()
            self.assertEqual((job["request"]["app_folder"], job["website"]["app_folder"], job["setup"]["facts"]), (folder.strip("/"), folder.strip("/"), {}))
            self.worker.finish(job, "needs_founder", problem="choose_website", result={"choices": ["apps/web", ""]})
        self.assertEqual(self.app.say().status_code, 202, "trying again keeps what they chose")
        self.assertEqual(self.worker.claim()["request"]["app_folder"], "apps/web")

    def test_they_say_what_is_not_right(self):
        self.connected()
        self.made_ready()
        self.assertTrue(self.app.website()["canStartOver"])
        self.assertEqual(self.app.say(note="  Our news belong under /stories, not /blog. ").json()["state"], "getting_ready")
        job = self.worker.claim()
        self.assertEqual(job["request"]["note"].strip(), "Our news belong under /stories, not /blog.")
        self.assertEqual((job["setup"]["method"], job["setup"]["facts"], [row["state"] for row in job["changes"]]), ({}, {}, ["dropped"]))
        self.assertFalse(is_ready(self.connection))
        self.worker.finish(job, "again", words="the machine stopped")
        self.app.say()
        self.assertIn("/stories", self.worker.claim()["request"]["note"], "it counts until they say something else")
        self.app.say(folder="site")
        self.assertEqual(self.worker.claim("connect"), None, "one that is told to end is not started twice")

    def test_another_choice_ends_what_is_being_worked_on_and_nothing_of_it_stays(self):
        self.connected()
        job = self.worker.claim()
        self.assertEqual(self.app.say(folder="site").status_code, 202)
        self.assertFalse(self.worker.beat(job, setup={"facts": {"host": "netlify"}}).json()["go_on"])
        self.worker.finish(job, "done", setup={"facts": {"articles_at": "/wrong"}, "method": {"format": "mlai-method-1"}}, changes=[change("setup")])
        self.assertEqual((self.jobs(), self.setup.facts, self.setup.method_version, WebsiteChange.objects.count()),
                         ([("connect", "cancelled"), ("connect", "queued")], {}, 0, 0))
        self.assertEqual(self.worker.claim()["request"]["app_folder"], "site")

    def test_they_correct_the_address(self):
        self.connected()
        for typed, saved in (("www.banksia.example/", "https://www.banksia.example"), ("http://Banksia.example/shop/", "https://banksia.example/shop"),
                             ("müller.example", "https://xn--mller-kva.example")):
            self.assertEqual(self.app.say(address=typed).status_code, 202, typed)
            self.assertEqual(self.connection.site_url, saved)
        self.assertEqual(self.jobs(), [("connect", "queued")])
        for typed in ("not an address", "localhost", "https://10.0.0.1", "banksia.example:8080", "https://ada:secret@banksia.example", "ftp://banksia.example", "http://["):
            self.assertEqual(self.refused(address=typed)[0], 400, typed)
        self.made_ready()
        self.assertEqual(self.app.say(address="new.banksia.example").json()["state"], "ready", "only the address is looked at")
        self.assertEqual(self.app.website()["other"]["text"], "Opening your website…")
        job = self.worker.claim()
        self.assertEqual((job["request"]["only"], job["website"]["address"], job["setup"]["facts"]["address"]), ("address", "https://new.banksia.example", ""))
        self.worker.finish(job, "done", setup={"facts": {"address": "https://new.banksia.example"}}, result={"address": "https://new.banksia.example"})
        now = self.app.website()
        self.assertEqual((now["state"], now["other"], now["website"]["address"]), ("ready", None, "new.banksia.example"))
        self.assertEqual(self.setup.method_version, 1)

    def test_a_worker_reads_what_they_typed_beside_where_it_leads(self):
        self.connected()
        self.made_ready()
        self.app.say(address="banksia.example")
        job = self.worker.claim()
        self.worker.finish(job, "done", setup={"facts": {"address": "https://shop.banksia.example"}}, result={"address": "https://shop.banksia.example"})
        website = queue.about(self.connection, self.setup)
        self.assertEqual((website["typed"], website["address"]), ("https://banksia.example", "https://shop.banksia.example"))

    def test_an_address_that_comes_while_we_work_is_taken_in(self):
        self.connected()
        job = self.worker.claim()
        self.app.say(address="new.banksia.example")
        self.assertFalse(self.worker.beat(job).json()["go_on"])
        self.worker.finish(job, "cancelled", saved={"agent": "so far"})
        again = self.worker.claim()
        self.assertEqual((again["id"], again["saved"], again["website"]["address"]), (job["id"], {"agent": "so far"}, "https://new.banksia.example"))

    def test_another_branch(self):
        self.connected()
        self.assertEqual(self.app.say(branch="website").status_code, 202)
        job = self.worker.claim()
        self.assertEqual((self.connection.branch, job["website"]["branch"], job["request"]["branch"]), ("website", "website", "website"))
        for wrong in ("a..b", "-x", "a b", "x.lock"):
            self.assertEqual(self.refused(branch=wrong)[0], 400, wrong)
        self.worker.finish(job, "again", words="the machine stopped")
        self.app.say(branch="website", note="Under /news, please")
        self.assertEqual(self.worker.claim()["request"]["branch"], "website", "it counts until they say something else")

    def test_a_worker_sees_which_branch_is_online(self):
        self.connected()
        job = self.worker.claim()
        self.assertNotIn("branch", job["request"], "nobody chose one")
        self.assertTrue(self.worker.beat(job, setup={"branch": "live"}).json()["go_on"])
        self.assertEqual((self.connection.branch, self.app.website()["website"]["branch"], self.setup.facts), ("live", "live", {}))
        self.worker.finish(job, "again", words="the machine stopped")
        self.app.say()
        self.assertEqual(self.worker.claim()["website"]["branch"], "live")

        self.app.say(branch="main")
        self.worker.beat(job, setup={"branch": "live"})
        self.assertEqual(self.connection.branch, "main", "the founder has said since that it is this one")

    def test_a_worker_finds_the_branch_under_another_name(self):
        self.connected()
        job = self.worker.claim()
        self.worker.finish(job, "later", again_in=0, setup={"branch": "trunk"})
        self.assertEqual((self.connection.branch, self.app.website()["state"]), ("trunk", "getting_ready"), "and nobody is asked")
        again = self.worker.claim()
        self.assertEqual((again["id"], again["website"]["branch"]), (job["id"], "trunk"))

    def test_what_is_not_text_or_not_a_folder(self):
        self.connected()
        for wrong in ({"folder": ["a"]}, {"folder": "../secrets"}, {"folder": "a" * 501}, {"note": {"a": 1}}, {"address": 7}):
            self.assertEqual(self.app.say(**wrong).status_code, 400, wrong)
        self.assertEqual(self.jobs(), [("connect", "queued")])

    def test_with_our_work_in_their_code_only_a_disconnect_takes_it_out(self):
        self.connected()
        self.made_ready()
        WebsiteChange.objects.update(state="live")
        self.assertFalse(self.app.website()["canStartOver"])
        for said in ({"folder": "site"}, {"note": "Another place, please"}):
            status, words = self.refused(**said)
            self.assertEqual(status, 409)
            self.assertIn("Disconnect it first", words)
        self.assertEqual(self.app.say(branch="trunk").status_code, 202, "a branch may get another name")
        self.assertEqual((self.connection.branch, self.app.website()["state"], self.jobs()), ("trunk", "ready", [("connect", "done")]))
        self.github.repository("ada/second")
        chosen = self.app.choose(self.github, "ada/second")
        self.assertEqual(chosen.status_code, 409)
        self.assertIn("ada/site", chosen.json()["detail"])
        self.assertEqual((self.connection.github_repo, self.app.website()["state"]), ("ada/site", "ready"))

    def test_another_repository(self):
        self.connected()
        self.made_ready()
        self.github.repository("ada/second", 88, default_branch="live")
        self.assertEqual(self.app.choose(self.github, "ada/second").status_code, 202)
        connection = self.connection
        self.assertEqual((connection.github_repo, connection.repository_id, connection.branch), ("ada/second", 88, "live"))
        self.assertEqual((self.app.website()["state"], WebsiteSetup.objects.get(connection=connection).facts), ("getting_ready", {}))
        self.assertEqual(self.worker.claim()["website"]["repository"], "ada/second")
        self.assertEqual(WebsiteChange.objects.exclude(state="dropped").count(), 0)

    def test_choosing_the_same_repository_again_when_its_branch_is_gone(self):
        self.connected()
        job = self.worker.claim()
        self.worker.finish(job, "needs_founder", problem="choose_website", result={"detail": "The branch main is gone from this repository."})
        now = self.app.website()
        self.assertEqual((now["button"]["does"], now["other"]["does"]), ("choose_repository", "try_again"))
        self.assertIn("The branch main is gone", now["words"])
        self.github.repositories[0]["default_branch"] = "trunk"
        self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 202)
        job = self.worker.claim()
        self.assertEqual((self.connection.branch, self.app.website()["state"], job["website"]["branch"]), ("trunk", "getting_ready", "trunk"))
        self.assertNotIn("branch", job["request"], "they chose the code, and not the branch in it")

    def test_who_is_only_on_the_team_reads_and_changes_nothing(self):
        self.connected()
        stranger = App(founder(), self.company)
        self.assertIn(stranger.http.get("/api/v1/my-startup/website", {"company_id": str(self.company.pk)}).status_code, (403, 404))
        self.assertIn(stranger.say(folder="site").status_code, (403, 404))
        self.assertEqual(self.jobs(), [("connect", "queued")])


@override_settings(**ON)
class AccessThatComesAndGoes(_Founder):
    INSTALLED = {"installation": {"id": 123}}

    def revoke(self):
        """A founder takes our access away on GitHub."""
        heard_from_github("installation", {**self.INSTALLED, "action": "suspend"})
        self.assertEqual(self.connection.state, "revoked")

    def test_access_that_was_taken_away_is_given_back_on_github(self):
        for event, said in (("installation", {"action": "unsuspend"}), ("installation", {"action": "new_permissions_accepted"}),
                            ("installation_repositories", {"action": "added", "repositories_added": [{"id": 1000}]})):
            with self.subTest(said["action"]):
                WebsiteJob.objects.all().delete()
                OrganizationContentConfig.objects.all().delete()
                WebsiteConnection.objects.all().delete()
                self.github = GitHub()
                self.connected()
                self.worker.finish(self.worker.claim(), "needs_founder", problem="reconnect_github", again_in=3600)
                self.revoke()
                now = self.app.website()
                self.assertEqual((now["state"], now["button"]["does"]), ("not_connected", "reconnect_github"))
                self.assertIsNone(self.worker.claim())
                heard_from_github(event, {**self.INSTALLED, **said})
                self.assertEqual((self.connection.state, self.app.website()["state"]), ("connected", "needs_you"))
                self.worker.finish(self.worker.claim(), "done", setup={"facts": FOUND, "method": {"format": "mlai-method-1"}}, result={"articles_at": "/blog"})
                self.assertEqual(self.app.website()["state"], "ready")

    def test_only_what_was_given_back_counts(self):
        self.connected()
        self.revoke()
        for event, said in (("installation", {"action": "suspend"}), ("installation", {"action": "deleted"}), ("push", {}),
                            ("installation_repositories", {"action": "added", "repositories_added": [{"id": 5}]}),
                            ("installation_repositories", {"action": "removed", "repositories_removed": [{"id": 1000}]})):
            heard_from_github(event, {**self.INSTALLED, **said})
        for odd in (None, [], {"installation": "123", "action": "unsuspend"}, {"installation": {"id": 9}, "action": "unsuspend"},
                    {**self.INSTALLED, "action": "added", "repositories_added": [None, {"id": "1000"}, {"id": True}]}):
            heard_from_github("installation_repositories", odd)
        self.assertEqual(self.connection.state, "revoked")

    def test_signing_in_again_goes_on_where_it_was(self):
        self.connected()
        job = self.worker.claim()
        self.worker.finish(job, "needs_founder", problem="reconnect_github", saved={"agent": "so far"}, again_in=86400)
        self.revoke()
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual((self.connection.state, self.app.website()["state"]), ("connected", "getting_ready"))
        again = self.worker.claim()
        self.assertEqual((again["id"], again["saved"]), (job["id"], {"agent": "so far"}))

    def test_a_ready_website_that_lost_access_is_ready_again_at_once(self):
        self.connected()
        self.made_ready()
        self.revoke()
        self.assertFalse(is_ready(self.connection))
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertTrue(is_ready(self.connection))
        self.assertEqual(self.jobs(), [("connect", "done")])

    def test_a_repository_with_another_name_is_the_same_one(self):
        self.connected()
        self.made_ready()
        self.github.repositories[0]["full_name"] = "ada/banksia-website"
        self.github.repository("ada/banksia")
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual((self.connection.github_repo, self.connection.repository_id, self.app.website()["state"]), ("ada/banksia-website", 1000, "ready"))

    def test_a_website_we_may_not_see_any_more_is_asked_for(self):
        self.connected()
        self.made_ready()
        self.revoke()
        elsewhere = GitHub()
        elsewhere.repository("ada/banksia", 5)
        self.assertEqual(self.app.connect(elsewhere), "multiple_repos", "it is never swapped for another one without them")
        self.assertEqual(self.connection.repository_id, 1000)

    def test_after_a_disconnect_it_is_as_new(self):
        self.connected()
        self.made_ready()
        self.app.leave("disconnect_keep", pages=0)
        with self.assertRaises(connecting.CantConnect):
            connecting.start_over(self.connection, self.user)
        self.worker.finish(self.worker.claim(), "done")
        before = self.connection.generation
        self.assertEqual((self.connection.state, self.app.website()["button"]["does"]), ("disconnected", "choose_repository"))
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual((self.connection.state, self.connection.generation, self.app.website()["state"]), ("connected", before + 1, "getting_ready"))
        self.assertEqual((self.setup.facts, self.setup.method_version), ({}, 0))

    def test_who_kept_the_articles_and_comes_back_after_another_website_can_still_take_them_out(self):
        self.connected()
        connecting.press(self.connection, self.user, folder="apps/web", branch="live")
        self.made_ready()
        first = self.connection
        WebsiteChange.objects.filter(state="waiting").update(state="live", landed={"seen_live_at": "2026-12-23T00:00:00Z"})
        self.assertEqual(self.app.leave("disconnect_keep").status_code, 202)
        self.worker.finish(self.worker.claim(), "done", result={"kept": 0})
        self.github.repository("ada/second", 88)
        self.assertEqual(self.app.choose(self.github, "ada/second").status_code, 202)
        self.assertEqual((self.connection.github_repo, self.app.leaving()["ways"][0]["words"]),
                         ("ada/second", "Nothing from MLAI is on your website, so nothing changes there."))
        self.app.leave("disconnect_keep")
        self.worker.finish(self.worker.claim("disconnect"), "done", result={"kept": 0})

        self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 202)
        there = self.connection
        self.assertNotEqual(there.pk, first.pk)
        self.assertEqual((there.repository_id, there.app_root, there.branch, self.app.website()["state"]), (1000, "apps/web", "live", "getting_ready"))
        self.assertEqual([row.state for row in there.website_changes.all()], ["live"])
        self.assertIn("disconnect_take_out", [way["does"] for way in self.app.leaving()["ways"]])


def _filled(about, word):
    """The same with the name of the startup in it."""
    return {key: value.format(word) if isinstance(value, str) else {name: text.format(word) for name, text in value.items()} if key == "files" else value
            for key, value in about.items()}
