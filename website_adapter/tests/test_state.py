"""Where a website stands, and who hears about it."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

import website_adapter
from content_factory.models import ContentFactoryCallbackEvent, OrganizationContentConfig
from content_factory.website_models import WebsiteConnection

from .. import queue, shown, tell, words
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from ..publishing import Website
from .support import KEY, Worker, founder, later, website


@override_settings(ROO_API_KEY=KEY)
class State(TestCase):
    def setUp(self):
        self.founder, self.worker = founder(), Worker()

    def after(self, kind, *turns, ready=True):
        """The website once a job of this ``kind`` took these turns."""
        WebsiteJob.objects.all().delete()
        site = website(self.founder, ready=ready)
        queue.ask(site, kind, about=("article-1:v1",) if kind in ("publish", "check") else ())
        for turn in turns:
            later(hours=2)
            job = self.worker.claim()
            if turn:
                self.assertEqual(self.worker.finish(job, **turn).status_code, 200)
        return website_adapter.state_of(site)

    def test_a_website_without_a_setup_is_not_ours(self):
        site = website(self.founder)
        self.assertTrue(website_adapter.on_new_path(site))
        site.website_setup.delete()
        self.assertFalse(website_adapter.on_new_path(site))
        for none in (site, None):
            self.assertEqual(website_adapter.state_of(none), {"state": "not_connected", "words": "", "action": None})

    def test_connecting(self):
        asks = {"state": "needs_founder", "problem": "site_does_not_build", "link": "https://vercel.com/ada/site"}
        for expected, turns in (("getting_ready", ()), ("getting_ready", (None,)), ("getting_ready", ({"state": "again"},)),
                                ("needs_you", (asks,)), ("needs_you", ({**asks, "again_in": 60}, None)), ("we_are_on_it", ({"state": "needs_us", "problem": "our_machine"},)),
                                ("cannot", ({"state": "done", "problem": "outside_system"},)), ("cannot", ({"state": "done", "problem": "host_takes_nothing"},)), ("ready", ({"state": "done", "setup": {"method": {"files": {}}}},)),
                                ("not_connected", ({"state": "cancelled"},))):
            self.assertEqual(self.after("connect", *turns, ready=False)["state"], expected, turns)
        said = self.after("connect", asks, ready=False)
        self.assertEqual(said["action"], {"does": "link", "text": "See what Vercel says", "link": "https://vercel.com/ada/site"})

    def test_a_ready_website_stays_ready_whatever_one_article_does(self):
        for turn in ({"state": "needs_us", "problem": "host_could_not_build"}, {"state": "needs_founder", "problem": "needs_review_on_github"}, None):
            self.assertEqual(self.after("publish", turn)["state"], "ready")

    def test_lost_access_shows_until_the_founder_gave_it_back(self):
        lost = {"state": "needs_founder", "problem": "reconnect_github"}
        self.assertEqual(self.after("publish", lost)["action"]["does"], "reconnect_github")
        site = website(self.founder, state="revoked")
        self.assertEqual((website_adapter.state_of(site)["state"], website_adapter.state_of(site)["action"]["does"]), ("not_connected", "reconnect_github"))

    def test_leaving(self):
        self.assertEqual(self.after("disconnect")["state"], "leaving")
        self.assertEqual(self.after("disconnect", {"state": "needs_founder", "problem": "needs_review_on_github"})["state"], "needs_you")
        self.assertEqual(self.after("disconnect", {"state": "needs_founder", "problem": "host_is_full"})["state"], "we_are_on_it", "it goes on tomorrow without them")

    def test_every_website_comes_here(self):
        site = website(self.founder)
        self.assertEqual((website_adapter.comes_here(None), website_adapter.comes_here(site), website_adapter.comes_here(WebsiteConnection())), (True, True, False))
        WebsiteSetup.objects.all().delete()
        self.assertEqual((website_adapter.on_new_path(site), website_adapter.comes_here(site)), (False, True), "one from before does with its owner's next press")

    def test_every_problem_has_one_plain_sentence(self):
        for problem in words.PROBLEMS:
            for host in ("vercel", "", "other", "replit", "chatgpt", "emergent"):
                said = words.said(problem, host=host, link="https://example.test/x")
                self.assertRegex(said["words"], r"^[A-Z][^{}\u2013\u2014]*\.$")
                self.assertEqual(said["action"] is not None, problem in words.FOUNDER - {"needs_setting"})
        self.assertIn("press Publish there", words.said("press_publish_at_host", host="lovable")["words"])
        self.assertEqual(words.said("press_publish_at_host", host="lovable")["action"], {"does": "link", "text": "Open Lovable", "link": "https://lovable.dev/projects"})
        self.assertIn("once you press Pull in the Git pane and then Publish there", words.said("press_publish_at_host", host="replit")["words"])
        self.assertIn("without it once you press Publish and then Update there", words.after_leaving("press_publish_at_host", host="bolt"))
        self.assertEqual(words.said("press_publish_at_host", host="chatgpt"), {
            "words": "It is in your code. ChatGPT shows it to visitors once you ask it to get the newest code from GitHub and publish your website.",
            "action": {"does": "link", "text": "Open ChatGPT", "link": "https://chatgpt.com/sites"}})
        without = "ChatGPT shows your website without it once you ask it to get the newest code from GitHub and publish your website."
        self.assertEqual((words.said("press_publish_at_host", host="chatgpt", off=True)["words"], words.after_leaving("press_publish_at_host", host="chatgpt")),
                         (f"It is out of your code. {without}", without))
        self.assertIsNone(words.said("needs_review_on_github")["action"], "a button that leads nowhere is worse than none")
        self.assertEqual([words.said("publish_it_yourself", host=host)["action"] for host in ("netlify", "")],
                         [{"does": "link", "text": "Open Netlify", "link": "https://app.netlify.com/"}, None], "a website somebody puts online by hand")
        for out in (words.said("publish_it_yourself", off=True)["words"], words.after_leaving("publish_it_yourself")):
            self.assertIn("yourself, do", out)
            self.assertIn("now, with the newest code from GitHub.", out, "an older copy on their own computer still has it, or never had it")
        self.assertEqual(words.said("publish_it_yourself", host="cloudflare"), {
            "words": "It is in your website's code, but the page doesn't show yet. If you usually publish your website yourself, do that now, with the newest code "
                     "from GitHub. We keep looking and tell you when it is live. Once Cloudflare follows your code on GitHub, one press here is enough.",
            "action": {"does": "link", "text": "Open Cloudflare", "link": "https://dash.cloudflare.com/?to=/:account/workers-and-pages"}})
        for host, link in (("", ""), ("github_pages", ""), ("vercel", "https://vercel.com/jane/site/left-out")):
            self.assertNotIn("one press here", words.said("publish_it_yourself", host=host, link=link)["words"], "nobody knows how, or it follows and has a rule")


@override_settings(ROO_API_KEY=KEY, MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True, COMMUNITY_CHAT_FRONTEND_URL="https://chat.mlai.au")
class Told(TestCase):
    """Once each: the founder when it is live or theirs to do, our staff when it is ours."""

    def setUp(self):
        self.founder, self.worker = founder(), Worker()
        self.website = website(self.founder)
        self.job = queue.ask(self.website, "publish", about=("article-1:v1",), user=self.founder, request={"articles": [{"title": "How to pitch"}]})

    def turn(self, **ending):
        later(hours=2)
        self.worker.finish(self.worker.claim(), **ending)
        for _ in range(3):
            self.assertEqual(tell.sweep()["status"], "completed")
        written = OrganizationContentConfig.objects.get(organization=self.website.organization).pillar_strategy or {}
        letters = [each for each in (written.get("founder_notices") or {}).get("outbox", {}).values() if each["channel"] == "email"]
        return list((written.get("ops_alerts") or {}).values()), sorted(letters, key=lambda letter: letter["at"])

    def test_the_founder_hears_what_to_do_and_then_that_it_is_live(self):
        asks = {"state": "needs_founder", "problem": "needs_review_on_github", "again_in": 60}
        self.turn(**asks)
        staff, letters = self.turn(**asks)
        self.assertEqual((staff, [letter["subject"] for letter in letters]), ([], ["Your article isn't on your website yet"]))
        self.assertIn("wants a review", letters[0]["body"])
        staff, letters = self.turn(state="done", result={"link": "https://example.test/blog/how-to-pitch"})
        self.assertEqual((staff, letters[1]["subject"], letters[1]["body"], letters[1]["link"]),
                         ([], "Your article is live!", "How to pitch is now on example.test.", "https://example.test/blog/how-to-pitch"))
        self.assertEqual(ContentFactoryCallbackEvent.objects.filter(event_type="founder_transition").count(), 4, "each by email and in chat")

    def test_a_website_we_can_not_open_is_not_called_live(self):
        _, letters = self.turn(state="done", result={"link": "https://example.test/blog/how-to-pitch", "opened": False})
        self.assertEqual([(letter["subject"], letter["body"]) for letter in letters],
                         [("Your article is published", "How to pitch is in your website's code. We couldn't check it on example.test.")])

    def test_where_the_founder_publishes_by_hand_the_letter_says_so_too(self):
        for host, words_there in (("lovable", "Lovable shows the change once you press Publish there."),
                                  ("chatgpt", "ChatGPT shows the change once you ask it to get the newest code from GitHub and publish your website.")):
            with self.subTest(host):
                WebsiteSetup.objects.update_or_create(connection=self.website, defaults={"facts": {"host": host, "publishes_by_hand": True}})
                _, letters = self.turn(state="done", result={"link": "https://example.test/blog/how-to-pitch", "opened": False})
                self.assertEqual(letters[-1]["body"], f"How to pitch is in your website's code. {words_there} We couldn't check it on example.test.")
                self.job = queue.ask(self.website, "publish", about=("article-1:v2",), user=self.founder, request={"articles": [{"title": "How to pitch"}]})

    def reads(self, problem, seen, **facts):
        """What the letter and the article say when it stops like this. ``seen``: visitors had something of ours before."""
        WebsiteSetup.objects.filter(connection=self.website).update(facts={"address": "https://www.banksia.example", **facts})
        WebsiteChange.objects.update_or_create(connection=self.website, number=1, kind="setup", state="live", defaults={
            "made": {"files": [{"path": "blog.html"}]}, "landed": {"seen_live_at": "2026-12-23T05:02:00+00:00"} if seen else {}})
        _, letters = self.turn(state="needs_founder" if problem in words.FOUNDER else "needs_us", problem=problem)
        now = shown.article(Website(self.website.organization), "article-1", "v1", not_ready="", may=True)
        WebsiteJob.objects.all().delete()
        self.job = queue.ask(self.website, "publish", about=("article-1:v1",), user=self.founder, request={"articles": [{"title": "How to pitch"}]})
        return letters[-1]["body"], now["words"]

    def test_an_article_that_does_not_show_may_be_in_the_wrong_code(self):
        wrong = "When we looked, your website at banksia.example was different from this code. If Vercel makes it from other code, disconnect your website here and connect it with that code."
        for differs, problem, seen in ((True, "publish_it_yourself", False), (True, "not_seen_live", False), (False, "publish_it_yourself", False), (True, "publish_it_yourself", True)):
            with self.subTest(differs=differs, problem=problem, seen=seen):
                for said in self.reads(problem, seen, host="vercel", live_differs=differs):
                    self.assertEqual(said.endswith(wrong), differs and not seen, said)
                    self.assertIn("We keep looking and tell you when it", said)

    def test_whoever_publishes_by_hand_reads_first_that_both_versions_have_to_be_the_same(self):
        """What is newer at their host may be gone once they did there what we say."""
        same = "When we looked, your website at banksia.example was different from this code. Make sure that ChatGPT and GitHub have the same version before you publish."
        for differs, seen in ((True, False), (False, False), (True, True)):
            with self.subTest(differs=differs, seen=seen):
                for said in self.reads("press_publish_at_host", seen, host="chatgpt", publishes_by_hand=True, live_differs=differs):
                    self.assertEqual(said.endswith(same), differs and not seen, said)
                    self.assertIn("ChatGPT shows it to visitors once you ask it to", said)

    def test_our_staff_hears_what_is_ours(self):
        staff, letters = self.turn(state="needs_us", problem="not_seen_live", again_in=900)
        self.assertEqual((len(staff), staff[0]["state"], staff[0]["alert_reason"]), (1, "pending", "website_work_needs_us"))
        self.assertEqual([letter["subject"] for letter in letters], ["Your article isn't on your website yet"], "they pressed, and may have left")
        self.assertIn("We keep looking", letters[0]["body"])
        said = {"work": "publish", "problem": "not_seen_live", "job": str(self.job.pk)}
        self.assertEqual({name: staff[0]["details"].get(name) for name in said}, said)
        self.assertEqual(WebsiteJob.objects.get().told, "not_seen_live")

    def test_our_staff_can_look_and_give_it_another_go(self):
        self.worker.finish(self.worker.claim(), "needs_us", problem="needs_a_person", words="Their menu is a picture")
        self.client.force_login(get_user_model().objects.create_superuser(email="staff@example.test", password="x"))
        for page in ("websitejob/", f"websitejob/{self.job.pk}/change/", "websitechange/", "websitesetup/", f"websitesetup/{self.website.pk}/change/"):
            self.assertEqual(self.client.get(f"/admin/website_adapter/{page}").status_code, 200, page)
        self.assertContains(self.client.get(f"/admin/website_adapter/websitejob/{self.job.pk}/change/"), "Their menu is a picture")
        self.assertIsNone(self.worker.claim())
        self.client.post("/admin/website_adapter/websitejob/", {"action": "try_again", "_selected_action": [str(self.job.pk)]})
        self.assertEqual(self.worker.claim()["id"], str(self.job.pk))

    def test_one_message_that_fails_is_tried_again_and_stops_no_other(self):
        self.worker.finish(self.worker.claim(), "needs_us", problem="our_machine")
        with patch("content_factory.founder_journey_alerts.queue_founder_journey_alert", side_effect=[RuntimeError, None]) as staff:
            self.assertEqual([tell.sweep()["told"] for _ in range(3)], [0, 1, 0])
        self.assertEqual(staff.call_count, 2)
