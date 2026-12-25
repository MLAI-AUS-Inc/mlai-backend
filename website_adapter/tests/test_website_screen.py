"""What a founder sees of their website in every state: on our screens, in older apps and in their letters."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from content_factory import founder_journey_cohort, founder_setup_state
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from founder_tools.models import VibeRaisingCompany
import website_adapter

from .. import queue, tell, words
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from ..older_screens import articles_page
from .support import KEY, App, Worker, change, founder, later, website

ADDRESS = "https://www.banksia.example"
#: How a problem ends, what the founder reads of it, and what they can press.
PROBLEMS = (
    ({"problem": "needs_setting", "result": {"detail": "It asks for STRIPE_KEY."}}, "STRIPE_KEY", "try_again", None),
    ({"problem": "site_does_not_build", "link": "https://vercel.com/ada/site"}, "doesn't build at Vercel", "link", None),
    ({"problem": "site_does_not_build"}, "doesn't build at Vercel", "link", None),
    ({"problem": "no_public_site"}, "Nothing answers", "address", "try_again"),
    ({"problem": "choose_website", "result": {"choices": ["apps/web", "apps/docs"]}}, "more than one website", None, "choose_repository"),
    ({"problem": "choose_website", "result": {"detail": "This repository is archived on GitHub, so nobody can change it."}}, "is archived", "choose_repository", "try_again"),
    ({"problem": "choose_website"}, "Choose where your articles belong", "choose_repository", "try_again"),
    ({"problem": "reconnect_github"}, "Connect GitHub again", "reconnect_github", "sign_in"),
)


@override_settings(ROO_API_KEY=KEY, MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True, COMMUNITY_CHAT_FRONTEND_URL="https://chat.mlai.au")
class WebsiteScreen(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        signed = patch("core.firebase_utils.create_signed_read_url", side_effect=lambda address, expires_in: f"https://signed.test/{address}")
        self.signed = signed.start()
        self.addCleanup(signed.stop)
        self.user, self.worker = founder(), Worker()

    def site(self, *, facts=None, changes=(), **values):
        """A website of a startup of their own, and their app with it open."""
        self.website = website(self.user, site_url=ADDRESS, **values)
        WebsiteSetup.objects.filter(connection=self.website).update(facts={"host": "vercel", "address": ADDRESS, "articles_at": "/blog", **(facts or {})})
        for row in changes:
            sent = change(**row)
            WebsiteChange.objects.create(connection=self.website, number=WebsiteChange.objects.filter(connection=self.website).count() + 1,
                                         **{name: sent[name] for name in ("id", "kind", "state", "article_id", "article_version", "made", "landed") if name in sent})
        self.company = VibeRaisingCompany.objects.get(organization=self.website.organization)
        self.app = App(self.user, self.company)
        return self.website

    def connecting(self, *turns, **values):
        """The same while its first connect job is where these turns left it."""
        WebsiteJob.objects.all().delete()
        self.site(ready=False, **values)
        self.job = queue.ask(self.website, WebsiteJob.CONNECT, user=self.user)
        for turn in turns:
            later(hours=2)
            self.worker.finish(self.worker.claim("connect"), **turn)
        return self.app.website()

    @staticmethod
    def pressed(now):
        return tuple(each and each["does"] for each in (now["button"], now["other"]))

    # --- one screen for each state

    def test_while_we_work_nobody_has_to_do_anything(self):
        now = self.connecting()
        self.assertEqual((now["state"], now["button"]), ("getting_ready", {"text": "Starting…", "does": "", "link": "", "busy": True, "step": ""}))
        self.assertIn("leave this page", now["words"])
        self.assertEqual((now["other"], now["found"], now["website"]["repository"], now["canChange"], now["pollAfterMs"]), (None, None, "ada/site", True, 4000))
        self.worker.beat(self.worker.claim(), step="Opening your website")
        self.assertEqual(self.app.website()["button"]["step"], "Opening your website")
        self.assertIn("longer than usual", self.connecting({"state": "again"}, {"state": "again"})["words"], "our second failure in a row")
        self.connecting()
        WebsiteJob.objects.filter(pk=self.job.pk).update(updated_at=timezone.now() - timedelta(minutes=25))
        self.assertIn("longer than usual", self.app.website()["words"], "nobody has begun")

    def test_each_problem_says_what_it_is_and_what_to_press(self):
        for turn, reads, button, other in PROBLEMS:
            with self.subTest(turn):
                now = self.connecting({"state": "needs_founder", **turn})
                self.assertEqual((now["state"], now["title"], *self.pressed(now)), ("needs_you", "Your website needs you", button, other))
                self.assertIn(reads, now["words"])
                self.assertFalse(now["button"] and now["button"]["busy"])
                said = self.app.say()
                self.assertEqual((said.status_code, said.json()["state"]), (202, "getting_ready"), "they can always have another go")

    def test_what_only_we_can_do(self):
        now = self.connecting({"state": "needs_us", "problem": "needs_a_person", "words": "The agent gave up twice"})
        self.assertEqual((now["state"], *self.pressed(now)), ("we_are_on_it", None, None))
        self.assertNotIn("agent", now["words"])
        now = self.connecting(*[{"state": "again", "words": "disk full"}] * 5)
        self.assertEqual((now["state"], *self.pressed(now)), ("we_are_on_it", "try_again", None))
        self.assertEqual(self.app.say().json()["state"], "getting_ready")

    def test_what_nobody_can_do(self):
        now = self.connecting({"state": "done", "problem": "outside_system", "result": {"detail": "Your articles are in WordPress."}})
        self.assertEqual((now["state"], *self.pressed(now)), ("cannot", "choose_repository", "try_again"))
        self.assertIn("WordPress", now["words"])
        self.assertEqual(self.app.say().json()["state"], "getting_ready", "they moved it since")
        now = self.connecting({"state": "done", "problem": "host_takes_nothing", "setup": {"facts": {"host": "emergent"}}})
        self.assertEqual((now["state"], *self.pressed(now)), ("cannot", "address", "try_again"))
        self.assertIn("online at Emergent, and Emergent takes no changes from GitHub", now["words"])
        self.assertEqual(self.app.say(address="new.banksia.example").json()["state"], "getting_ready", "it is online somewhere else")
        self.assertEqual(self.worker.claim("connect")["request"].get("only"), None, "nobody has looked at their code yet")

    def test_a_ready_website_says_where_articles_go(self):
        page = {"kind": "setup"}
        old_blog = {"kind": "setup", "state": "live", "made": {"files": [], "addresses": ["/blog"]}}
        for changes, reads in (([page], "together with your first article"), ([{**page, "state": "live"}], "Your articles page is in your website's code"),
                               ([{**page, "state": "live", "landed": {"seen_live_at": "2026-12-23T05:02:00+00:00"}}], "Your articles page is on your website"),
                               ([old_blog], "where your other articles are"), ([old_blog, {"state": "live"}], "where your other articles are")):
            self.site(changes=changes)
            now = self.app.website()
            self.assertEqual((now["state"], *self.pressed(now), now["found"]["articlesAt"]), ("ready", "articles", None, "banksia.example/blog"))
            self.assertIn(reads, now["words"])
            self.assertEqual(now["canStartOver"], changes in ([page], [old_blog]), "until something of ours is in their code")

    def test_a_website_with_articles_of_its_own_keeps_its_page(self):
        """We added something to its code all the same, so that it takes ours too."""
        for state in ("waiting", "live"):
            with self.subTest(state=state):
                self.site(changes=[{"kind": "setup", "state": state}])
                WebsiteJob.objects.create(connection=self.website, kind="connect", state="done", result={"had_articles": True, "changes_code": True})
                WebsiteJob.objects.create(connection=self.website, kind="connect", state="done", request={"only": "address"}, result={"address": ADDRESS})
                self.assertEqual(self.app.website()["words"], words.BESIDE)

    def test_it_says_so_from_the_first_moment_that_it_is_ready(self):
        """The record is saved before the older app's open work at GitHub is tidied up, which took five minutes at mlai.au."""
        for newest, reads in (("/articles/one", words.BESIDE), ("", words.WITH_THE_FIRST)):
            with self.subTest(newest=newest):
                self.site(facts={"newest_article": newest}, changes=[{"kind": "setup", "state": "waiting"}])
                WebsiteJob.objects.create(connection=self.website, kind="connect", state="working")
                self.assertEqual(self.app.website()["words"], reads)

    def test_a_ready_website_that_nobody_could_open(self):
        self.site(facts={"address": ""})
        now = self.app.website()
        self.assertEqual((now["state"], now["other"]["text"], now["other"]["does"]), ("ready", "Correct the address", "address"))
        self.assertIn("couldn't open your website at banksia.example", now["words"])
        self.site(facts={"address": "", "articles_at": "/"})
        WebsiteConnection.objects.filter(pk=self.website.pk).update(site_url="")
        self.website.organization.domain = ""
        self.website.organization.save()
        now = self.app.website()
        self.assertEqual((now["other"]["text"], now["website"]["address"], now["found"]["articlesAt"]), ("Add the address", "", "/"))

    def test_a_ready_website_whose_visitors_see_another_one(self):
        """They may have chosen the wrong code, or changed their website elsewhere since. Nothing waits for that."""
        differs, page = {"live_differs": True}, {"kind": "setup"}
        by_hand = {**differs, "host": "chatgpt", "publishes_by_hand": True}
        for facts, reads in ((differs, "If Vercel makes it from other code, choose that code instead."), ({**differs, "host": ""}, "If your host makes it from other code, choose that code instead."),
                             (by_hand, "Make sure that ChatGPT and GitHub have the same version before you publish, or choose the code it comes from.")):
            with self.subTest(reads):
                self.site(facts=facts, changes=[page])
                now = self.app.website()
                self.assertEqual((now["state"], *self.pressed(now)), ("ready", "articles", "choose_repository"))
                self.assertEqual(now["words"], f"{words.WITH_THE_FIRST} When we looked, your website at banksia.example was different from this code. {reads}")
        for kind, state, stays in (("removal", "live", True), ("article", "dropped", False)):       # That nobody finds an article says nothing about whose website it is.
            with self.subTest("they tried an article", kind=kind):
                self.site(facts=differs, changes=[page, {"kind": kind, "state": state, "landed": {"seen_live_at": "2026-12-23T05:02:00+00:00"}}])
                self.assertEqual("was different from this code" in self.app.website()["words"], stays)
        for facts, changes in (({"live_differs": False}, [page]), ({"live_differs": None}, [page]), (differs, [{**page, "state": "live"}]), (differs, [{**page, "state": "publishing"}]),
                               (differs, [{**page, "state": "live", "landed": {"seen_live_at": "2026-12-23T05:02:00+00:00"}}])):
            with self.subTest(changes=changes, facts=facts):
                self.site(facts=facts, changes=changes)
                now = self.app.website()
                self.assertEqual((now["state"], *self.pressed(now)), ("ready", "articles", None), "nobody could tell, or it is the right code, or something of ours is in it")
                self.assertNotIn("different", now["words"])
        self.site(facts=differs, changes=[page])
        self.app.say(address="new.banksia.example")
        self.worker.finish(self.worker.claim(), "done", setup={"facts": {"address": "https://new.banksia.example"}}, result={"address": "https://new.banksia.example"})
        now = self.app.website()
        self.assertEqual((now["website"]["address"], *self.pressed(now)), ("new.banksia.example", "articles", None), "that was another address")

    def test_pictures_of_what_we_found_and_none_when_storage_is_away(self):
        self.site()
        pictures = [{"page": page, "width": "computer", "address": "website-adapter/a/b/c.jpg"} for page in ("/blog", "/", "/blog/one")]
        pages = [{**each, "width": width, "address": f"website-adapter/a/b/{number}-{width}.html.gz"} for number, each in enumerate(pictures) for width in ("computer", "phone")]
        WebsiteJob.objects.create(connection=self.website, kind="connect", state="done", result={"pictures": pictures, "pages": pages})
        WebsiteJob.objects.create(connection=self.website, kind="connect", state="cancelled")
        WebsiteJob.objects.create(connection=self.website, kind="connect", state="done", request={"only": "address"}, result={"address": ADDRESS})
        now = self.app.website()["found"]["pages"]
        self.assertEqual([(each["name"], each["text"], each["place"]) for each in now],
                         [("article", "How an article looks", "/blog/one"), ("articles", "Your articles page", "/blog"), ("home", "Your home page", "/")])
        self.assertTrue(all(each[width].startswith("/api/v1/my-startup/built-page/") for each in now for width in ("computer", "phone")))
        found = self.app.website()["found"]["pictures"]
        self.assertEqual([each["text"] for each in found], ["Your articles page", "Your home page", "How an article looks"])
        words = self.app.website()["words"]
        self.assertIn("sample articles of ours", words)
        self.assertIn("because your keys stay with you", words, "their own map may say that it has none")
        self.assertTrue(found[0]["link"].startswith("https://signed.test/website-adapter/"))
        self.app.website()
        self.assertEqual(self.signed.call_count, 1, "an open screen asks again and again, and the picture stays the same")
        cache.clear()
        self.signed.side_effect = OSError("away")
        self.assertEqual((self.app.website()["found"]["pictures"], self.app.website()["state"]), ([], "ready"))
        self.assertNotIn("pictures", self.app.website()["words"])

    def test_leaving(self):
        self.site()
        queue.ask(self.website, WebsiteJob.DISCONNECT)
        now = self.app.website()
        self.assertEqual((now["state"], now["button"]["text"], now["button"]["busy"], now["canStartOver"]), ("leaving", "Starting…", True, False))
        said = self.app.say(note="Wait")
        self.assertEqual(said.status_code, 409)
        self.assertIn("being disconnected", said.json()["detail"])
        self.assertEqual(self.app.say().json()["state"], "leaving", "trying again does not bring it back")
        self.assertEqual(WebsiteJob.objects.count(), 1)

    def test_a_founder_who_comes_back_to_the_screen_is_seen_soon(self):
        self.connecting({"state": "needs_founder", "problem": "site_does_not_build", "again_in": 86400})
        self.assertIsNone(self.worker.claim())
        WebsiteJob.objects.update(updated_at=timezone.now() - timedelta(minutes=1))
        self.app.website()
        self.assertIsNotNone(self.worker.claim())

    # --- who may

    def test_somebody_of_the_team_reads_and_only_the_owner_changes(self):
        self.connecting({"state": "needs_founder", "problem": "choose_website", "result": {"choices": ["a", "b"]}})
        mate = founder("bo")
        OrganizationContentConfig.objects.filter(organization=self.website.organization).update(pillar_strategy={"startup_team": {
            "version": 1, "owner_user_id": self.user.pk, "frozen": False, "requests": [], "invite": None, "history": [],
            "members": [{"user_id": mate.pk, "state": "active", "rights": {"publish": True}}]}})
        with override_settings(MY_STARTUP_TEAM_ENABLED=True):
            app = App(mate, self.company)
            now = app.website()
            self.assertEqual((now["state"], now["words"], now["button"], now["other"], now["choices"], now["canChange"], now["canStartOver"]),
                             ("needs_you", "Ask the owner of your startup to do this.", None, None, [], False, False))
            self.assertIn(app.say(folder="a").status_code, (403, 404))
            self.assertEqual(WebsiteJob.objects.get().state, "needs_founder")
            WebsiteJob.objects.update(state="working", problem="")
            self.assertEqual((app.website()["button"]["busy"], app.website()["words"]), (True, self.app.website()["words"]))

    # --- older apps

    def test_older_apps_know_where_it_stands(self):
        self.site()
        self.assertEqual(articles_page(self.website), {"articlesPage": "verified"})
        self.assertTrue(founder_journey_cohort.has_connected_website(self.website.organization))
        self.connecting()
        self.assertEqual(articles_page(self.website), {"articlesPage": "working"})
        self.assertFalse(founder_journey_cohort.has_connected_website(self.website.organization))
        for turn, expected in (({"state": "needs_founder", "problem": "no_public_site"}, ("ask", "add_website", "Check the address")),
                               ({"state": "needs_founder", "problem": "choose_website"}, ("ask", "choose_repository", "Choose your website")),
                               ({"state": "needs_founder", "problem": "reconnect_github"}, ("ask", "authorize_github", "Connect GitHub")),
                               ({"state": "needs_founder", "problem": "site_does_not_build", "link": "https://vercel.com/x"}, ("ask", "deploy_site", "See what Vercel says")),
                               ({"state": "needs_founder", "problem": "needs_setting"}, ("ask", "set_up_articles_page", "Try again")),
                               ({"state": "done", "problem": "outside_system"}, ("ask", "choose_repository", None)),
                               ({"state": "needs_us", "problem": "needs_a_person"}, ("fixing", None, None)), ({"state": "cancelled"}, ("not_started", None, None))):
            self.connecting(turn)
            said = articles_page(self.website)
            self.assertEqual((said["articlesPage"], said.get("articlesPageAsk"), said.get("askLabel")), expected, turn)

    def test_the_older_list_of_steps_says_the_same(self):
        self.site()
        config = OrganizationContentConfig.objects.get(organization=self.website.organization)
        said = founder_setup_state._articles_page_facts(self.website.organization, company=self.company, config=config, user=self.user, marker={},
                                                        connection=self.website, setup_run=None)
        self.assertEqual(said, {"articlesPage": "verified"})

    def test_buttons_of_older_apps(self):
        self.connecting({"state": "needs_founder", "problem": "needs_setting"})

        def press(action):
            return self.app.http.post(f"/api/v1/my-startup/vibe-marketing/website-connection/{action}", {"company_id": str(self.company.pk), "website_connection_id": str(self.website.pk),
                                                      "connection_generation": self.website.generation}, format="json")

        for action in ("verify", "prepare", "reconnect"):
            WebsiteJob.objects.update(state="needs_founder", problem="needs_setting")
            answer = press(action)
            self.assertLess(answer.status_code, 300, (action, answer.content))
            self.assertEqual(website_adapter.state_of(self.website)["state"], "getting_ready", action)
        for action in ("pause", "reset"):
            answer = press(action)
            self.assertIn(answer.status_code, (400, 404, 409), action)
            self.assertEqual(WebsiteConnection.objects.get().state, "connected", action)
        self.assertIn("Update your app", press("pause").content.decode())

    # --- letters

    def letters(self):
        for _ in range(2):
            self.assertEqual(tell.sweep()["status"], "completed")
        written = OrganizationContentConfig.objects.get(organization=self.website.organization).pillar_strategy or {}
        rows = [each for each in (written.get("founder_notices") or {}).get("outbox", {}).values() if each["channel"] == "email"]
        return [(each["subject"], each["body"]) for each in rows], [each["details"]["problem"] for each in (written.get("ops_alerts") or {}).values()]

    def test_a_founder_who_left_hears_how_it_ended(self):
        ready = {"state": "done", "setup": {"method": {"files": {}}}}
        for turn, subject, body in (({**ready, "result": {"articles_at": "/blog", "changes_code": True}}, "Your website is ready for articles", words.WITH_THE_FIRST),
                                    ({**ready, "result": {"articles_at": "/blog", "changes_code": False}}, "Your website is ready for articles", words.BESIDE),
                                    ({**ready, "result": {"articles_at": "/blog", "changes_code": True, "had_articles": True}}, "Your website is ready for articles", words.BESIDE),
                                    ({"state": "done", "setup": {"facts": {"live_differs": True}}, "result": {"articles_at": "/blog", "changes_code": True}}, "Your website is ready for articles",
                                     f"{words.WITH_THE_FIRST} When we looked, your website at banksia.example was different from this code. If Vercel makes it from other code"),
                                    ({"state": "needs_founder", "problem": "no_public_site"}, "Your website isn't ready for articles yet", "Nothing answers"),
                                    ({"state": "needs_us", "problem": "our_machine"}, "Your website isn't ready for articles yet", "we are on it"),
                                    ({"state": "done", "problem": "outside_system", "result": {"detail": "They are in Webflow."}}, "We can't add articles to your website", "Webflow"),
                                    ({"state": "done", "problem": "host_takes_nothing", "setup": {"facts": {"host": "emergent"}}}, "We can't add articles to your website", "Emergent takes no changes")):
            with self.subTest(turn):
                self.connecting(turn)
                (told, *more), _ = self.letters()
                self.assertEqual((told[0], more), (subject, []))
                self.assertIn(body, told[1])
        self.connecting({"state": "cancelled"})
        self.assertEqual(self.letters()[0], [])

    def test_switching_letters_on_later_sends_nothing_old(self):
        said = {"state": "needs_founder", "problem": "no_public_site"}
        self.connecting(said)
        with override_settings(ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE=str(timezone.now().date() + timedelta(days=2))):
            self.assertEqual(tell.sweep(), {"status": "completed", "told": 0, "ended": 0})
        with override_settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=False):
            self.assertEqual(tell.sweep(), {"status": "shadow", "told": 1, "ended": 0})
        self.assertEqual(self.letters()[0], [])

    def test_an_address_that_was_corrected_is_no_news(self):
        self.site()
        self.app.say(address="new.banksia.example")
        self.worker.finish(self.worker.claim(), "done", result={"address": "https://new.banksia.example"})
        self.assertEqual(self.letters()[0], [])

    @override_settings(WEBSITE_ADAPTER_DAILY_USD=5)
    def test_when_todays_money_is_spent_our_staff_hears_it(self):
        self.connecting()
        spent = website(founder("bo"))
        WebsiteJob.objects.create(connection=spent, kind="connect", state="done", usd=5)
        self.assertIsNone(self.worker.claim("connect"))
        queue.ask(self.website, WebsiteJob.PUBLISH, about=["article-1:v1"])
        self.assertEqual(self.worker.claim("connect", "publish")["kind"], "publish", "what a founder pressed Publish for goes on")
        WebsiteJob.objects.filter(kind="publish").delete()
        WebsiteJob.objects.filter(pk=self.job.pk).update(updated_at=timezone.now() - timedelta(minutes=30), created_at=timezone.now() - timedelta(minutes=30))
        self.assertEqual(self.letters(), ([], ["todays_money_is_spent"]))

    @override_settings(WEBSITE_ADAPTER_DAILY_USD=5)
    def test_when_todays_money_is_spent_a_founder_reads_when_we_begin(self):
        self.connecting()
        WebsiteJob.objects.create(connection=website(founder("bo")), kind="connect", state="done", usd=5)
        now = self.app.website()
        self.assertEqual((now["state"], now["button"]["text"]), ("getting_ready", "Waiting for its turn…"))
        self.assertRegex(now["words"], r"begin with yours in about (an hour|\d+ hours)\. You can leave this page")
        self.job.refresh_from_db()
        for hour, minute, reads in ((3, 30, "21 hours"), (22, 59, "2 hours"), (23, 10, "an hour")):
            with patch.object(queue.timezone, "now", return_value=timezone.now().replace(hour=hour, minute=minute)):
                WebsiteJob.objects.filter(state="done").update(updated_at=queue.timezone.now())
                self.assertEqual(queue.begins_tomorrow(self.job), reads)
        WebsiteJob.objects.filter(state="done").update(updated_at=timezone.now())
        with override_settings(WEBSITE_ADAPTER_DAILY_USD=0):
            self.assertNotIn("begin with yours", self.app.website()["words"], "we stopped, and don't begin tomorrow either")
        with override_settings(WEBSITE_ADAPTER_DAILY_USD=6):
            self.assertNotIn("begin with yours", self.app.website()["words"])

    def test_our_staff_can_have_a_website_worked_out_again(self):
        self.site(changes=[{"kind": "setup"}])
        self.client.force_login(get_user_model().objects.create_superuser(email="staff@example.test", password="x"))
        press = {"action": "work_out_again", "_selected_action": [str(self.website.pk)]}
        self.client.post("/admin/website_adapter/websitesetup/", press)
        self.assertEqual((self.app.website()["state"], WebsiteChange.objects.get().state, WebsiteJob.objects.get().kind), ("getting_ready", "dropped", "connect"))
        WebsiteJob.objects.all().delete()
        queue.ask(self.website, WebsiteJob.DISCONNECT)
        self.assertContains(self.client.post("/admin/website_adapter/websitesetup/", press, follow=True), "is being disconnected")
