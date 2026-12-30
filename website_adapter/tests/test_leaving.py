"""One press takes an article, or all of them, off a founder's website, or ends the connection with it."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection as database
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import website_adapter
from content_factory.models import NotificationChannel, OrganizationContentConfig, ResearchAutomation
from content_factory.website_models import WebsiteConnection
from founder_tools.models import VibeRaisingCompany
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from .. import connecting, ending, files, leaving, publishing, queue, tell, ways_out
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import KEY, App, change, founder, later, packed, website
from .test_publishing import _Startup

DISCONNECT, PUBLISH, REMOVE = WebsiteJob.DISCONNECT, WebsiteJob.PUBLISH, WebsiteJob.REMOVE


class Storage:
    """Our private storage: the names of the files in it, and how often it was asked for a list."""

    def __init__(self):
        self.files, self.away, self.asked = [], False, 0

    def list_blobs(self, *, prefix, versions, timeout, retry):
        self.asked += 1
        if self.away:
            raise OSError("no route")
        return [SimpleNamespace(name=name, generation=1) for name in self.files if name.startswith(prefix)]

    def blob(self, name, generation):
        return SimpleNamespace(delete=lambda timeout, retry: self.files.remove(name))


class _OnTheirWebsite(_Startup):
    """A founder with two of our articles on their website, and the articles page that came with the first."""

    def begin(self, *, page=True, articles=2, **values):
        super().begin(**values)
        self.storage = Storage()
        patcher = patch("core.firebase_utils.get_storage_bucket", return_value=self.storage)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.page = change("setup", state="live", landed={"at": "2026-12-23T04:00:00+00:00"}, made={"addresses": ["/blog"], "files": change()["made"]["files"] if page else []})
        there = [self.live(article) for article in (self.one, self.two)[:articles]]
        self.record(self.page, *there)
        self.rows = {row["article_id"]: row["id"] for row in there}

    def presses(self, *articles):
        """What brought them there. It keeps what each of them says, for whoever looks for it later."""
        for article in articles:
            queue.ask(self.website, WebsiteJob.PUBLISH, about=[queue.of_article(article.pk, article.version)], request={"articles": [self.written.package_of(article)]})
            self.turn("done")

    def gone(self, *articles, page=False):
        """What a worker says when these came off."""
        out = [self.rows[str(article.pk)] for article in articles] + ([self.page["id"]] if page else [])
        return change("removal", article_id="", state="live", takes_out=out)

    def told(self, *articles, **more):
        """The result of a job that took these off."""
        return {"removed": [{"article_id": str(article.pk), "title": article.title, "link": ""} for article in articles], "articles_page": "stays",
                "their_own": [], "edited": [], "still_named": [], "by_hand": [], "pull_request": "https://github.com/ada/site/pull/9", **more}

    def way(self, does, article=None):
        seen = self.app.leaving(article)
        return next((way for way in (*seen["ways"], seen["article"]) if way and way["does"] == does), None)


@override_settings(ROO_API_KEY=KEY)
class Choices(_OnTheirWebsite, TestCase):
    """What a founder reads before they press."""

    def test_each_way_says_how_many_pages_stop_working(self):
        self.begin()
        seen = self.app.leaving()
        self.assertEqual([(way["does"], way["pages"]) for way in seen["ways"]], [("remove_all", 3), ("disconnect_keep", 0), ("disconnect_take_out", 3)])
        everything, keep, out = (way["words"] for way in seen["ways"])
        self.assertTrue(everything.startswith("3 pages will stop working: 2 articles and your articles page. Your website stays connected"), everything)
        self.assertEqual(keep, "No page stops working: 2 articles and your articles page stay on your website, in your own code. MLAI can't change them any more.")
        self.assertTrue(out.startswith("3 pages will stop working: 2 articles and your articles page. All that MLAI added to your code goes"), out)
        self.assertEqual(seen["ways"][0]["list"], [{"title": "How to pitch", "link": "https://example.test/blog/how-to-pitch"},
                                                   {"title": "How to hire", "link": "https://example.test/blog/how-to-hire"},
                                                   {"title": "Your articles page", "link": "https://example.test/blog"}])
        self.assertEqual((seen["article"], seen["now"], seen["last"], seen["website"]["state"]), (None, None, None, "ready"))

    def test_an_article_from_before_has_no_page_of_its_own_here(self):
        self.begin()
        self.assertIn("Your website stays connected, and you still have your articles here.", self.way("remove_all")["words"])
        WebsiteChange.objects.filter(pk=self.rows[str(self.one.pk)]).update(imported=True)
        self.assertIn("Your newer articles stay here, and the older ones stay in the history of your code on GitHub.", self.way("remove_all")["words"])
        for does in ("remove_all", "disconnect_take_out"):
            self.assertTrue(self.way(does)["words"].startswith("Up to 3 pages will stop working: 2 articles and your articles page."), "nobody opened its page to see whether it is still there")
        WebsiteChange.objects.filter(pk__in=self.rows.values()).update(imported=True)
        self.assertIn("Your website stays connected. The articles stay in the history of your code on GitHub.", self.way("remove_all")["words"])

    def test_the_articles_page_goes_with_the_last_article(self):
        self.begin()
        one = self.way("remove_article", self.one)
        self.assertEqual((one["pages"], one["words"], one["button"]), (1, "1 page will stop working: this article. Everything else on your website stays as it is.", "Take it off"))
        self.app.leave("remove_article", self.two)
        self.turn("done", changes=[self.gone(self.two)], result=self.told(self.two))
        last = self.way("remove_article", self.one)
        self.assertEqual(last["pages"], 2)
        self.assertIn("this article and your articles page. The page comes back with your next article.", last["words"])
        self.assertIsNone(self.app.leaving(self.two)["article"], "it isn't there any more")

    def test_the_last_article_that_stays_counts_and_not_one_on_its_way_off(self):
        self.begin()
        self.app.leave("remove_article", self.two)
        self.assertEqual(self.way("remove_article", self.one)["pages"], 2)

    def test_a_blog_they_had_before_stays(self):
        self.begin(page=False)
        self.assertEqual([way["pages"] for way in self.app.leaving()["ways"]], [2, 0, 2])
        self.assertIn("2 pages will stop working: the 2 articles from MLAI.", self.way("remove_all")["words"])
        self.assertNotIn("articles page", self.way("disconnect_take_out")["words"])

    def test_a_page_that_lists_articles_of_their_own_stays(self):
        """We added something to their code all the same, so that it takes ours too."""
        self.begin()
        WebsiteJob.objects.create(connection=self.website, kind="connect", state="done", result={"had_articles": True})
        everything, keep, out = self.app.leaving()["ways"]
        self.assertEqual([each["pages"] for each in (everything, keep, out)], [2, 0, 2])
        self.assertEqual(everything["words"], "2 pages will stop working: the 2 articles from MLAI. Your website stays connected, and you still have your articles here.")
        self.assertNotIn("Your articles page", [each["title"] for each in (*everything["list"], *out["list"])])
        self.app.leave("remove_article", self.two)
        self.assertEqual((self.way("remove_article", self.one)["pages"], self.way("remove_article", self.one)["words"]),
                         (1, "1 page will stop working: this article. Everything else on your website stays as it is."), "also with the last of ours")

    def test_whoever_leaves_before_anything_was_added_has_nothing_to_take_out(self):
        """Their articles page was there before us, so our first row holds how their website is built, and no file."""
        self.begin(articles=0)
        row = WebsiteChange.objects.get(kind="setup")
        row.made = {**row.made, "files": []}
        row.save(update_fields=["made"])
        self.assertEqual([way["words"] for way in self.app.leaving()["ways"]], ["Nothing from MLAI is on your website, so nothing changes there."])
        self.app.leave("disconnect_keep")
        self.worker.finish(self.worker.claim(), "done", result={"kept": 0})
        last = self.app.leaving()["last"]
        self.assertEqual((last["title"], "To take them out later" in last["words"]), ("Your website is disconnected", False))
        self.assertNotIn("by_hand", [each["does"] for each in last["buttons"]])

    def test_a_website_with_nothing_of_ours_is_simply_disconnected(self):
        self.begin(articles=0)
        self.assertEqual([(way["does"], way["pages"]) for way in self.app.leaving()["ways"]], [("remove_all", 1), ("disconnect_keep", 0), ("disconnect_take_out", 1)],
                         "the articles page can be there without an article")
        alone = self.way("remove_all")
        self.assertEqual((alone["title"], alone["button"], alone["words"].partition(" The articles page stays if")[0]), (
            "Take your articles page off", "Take it off", "1 page will stop working: your articles page. Your website stays connected, and the page comes back with your next article."))
        WebsiteChange.objects.all().delete()
        [way] = self.app.leaving()["ways"]
        self.assertEqual((way["does"], way["title"], way["words"]), ("disconnect_keep", "Disconnect your website", "Nothing from MLAI is on your website, so nothing changes there."))
        self.assertEqual(self.app.leave("remove_all", pages=0).json()["detail"], "Nothing from MLAI is on your website.")

    def test_a_website_that_only_has_code_of_ours_and_no_page(self):
        self.begin(articles=0)
        WebsiteChange.objects.update(made={"addresses": [], "files": [{"path": "content/config.ts", "before": None, "after": {"sha": "a1", "mode": "100644"}, "text": True}]})
        self.assertEqual([(way["does"], way["pages"], way["words"].partition(".")[0]) for way in self.app.leaving()["ways"]],
                         [("disconnect_keep", 0, "No page stops working"), ("disconnect_take_out", 0, "No page stops working")])
        self.assertEqual(self.app.leave("disconnect_take_out", pages=0).status_code, 202)

    def test_an_article_that_was_deleted_here_is_still_there_and_has_a_name(self):
        self.begin()
        self.written.articles.remove(self.one)
        self.assertEqual(self.way("remove_all")["list"][0], {"title": "How to pitch", "link": "https://example.test/blog/how-to-pitch"})
        self.assertEqual(self.way("remove_all")["pages"], 3)

    def test_before_there_is_a_website(self):
        self.begin()
        OrganizationContentConfig.objects.update(website_connection=None)
        seen = self.app.leaving()
        self.assertEqual((seen["ways"], seen["now"], seen["last"], seen["website"]["state"]), ([], None, None, "not_connected"))
        self.assertEqual(self.app.leave("disconnect_keep").json()["detail"], "Your website isn't connected.")


@override_settings(ROO_API_KEY=KEY)
class Press(_OnTheirWebsite, TestCase):
    def setUp(self):
        self.begin()

    # --- off their website

    def test_one_article_comes_off_with_one_press(self):
        published = queue.ask(self.website, PUBLISH, about=[f"{self.one.pk}:v1"], request={"articles": [
            {"article_id": str(self.one.pk), "version": "v1", "title": "How to pitch", "date": "2026-12-20"}]})
        self.turn("done")
        self.one.title, self.one.version = "How to pitch better", "v2"
        answer = self.app.leave("remove_article", self.one)
        self.assertEqual((answer.status_code, answer.json()["now"]["buttons"]), (202, [{"text": "Starting…", "does": "", "link": "", "busy": True, "step": ""}]))
        job = self.worker.claim()
        self.assertEqual((job["kind"], job["request"]["articles"], job["request"]["pressed"]["by"], "all" in job["request"], job["author"]["login"]),
                         ("remove", [{"article_id": str(self.one.pk), "title": "How to pitch", "date": "2026-12-20"}], self.founder.pk, False, "ada-codes"),
                         "with the title it has on the website")
        self.worker.beat(job, step="Checking your website without it")
        for now in (self.app.see(self.one), self.app.leaving(self.one)["now"]):
            self.assertEqual((now["state"], now.get("button") or now["buttons"][0]), ("removing", {"text": "Checking…", "does": "", "link": "", "busy": True, "step": "Checking your website without it"}))
        self.assertEqual((self.app.leaving(self.one)["article"], len(self.app.leaving()["ways"])), (None, 3))
        self.worker.finish(job, "done", changes=[self.gone(self.one)], result=self.told(SimpleNamespace(pk=self.one.pk, title="How to pitch")))
        self.assertEqual((self.app.see(self.one)["state"], self.app.see(self.two)["state"]), ("ready", "live"))
        last = self.app.leaving()["last"]
        self.assertEqual((last["title"], last["words"], last["notes"]), ("Your article is off your website", "How to pitch is no longer on example.test.", []))
        self.assertEqual(last["buttons"], [{"text": "See the change on GitHub", "does": "link", "link": "https://github.com/ada/site/pull/9", "busy": False, "step": ""}])
        self.assertEqual(published.kind, PUBLISH)

    def test_pressing_twice_does_it_once(self):
        for does, article in (("remove_article", self.one), ("remove_all", None), ("remove_article", self.two), ("disconnect_take_out", None), ("disconnect_take_out", None)):
            WebsiteJob.objects.all().delete()
            for _ in range(3):
                self.assertEqual(self.app.leave(does, article, pages=self.pages(does, article)).status_code, 202, does)
            self.assertEqual(WebsiteJob.objects.count(), 1)

    def pages(self, does, article):
        return 1 if article else 3

    def test_only_what_the_founder_read_is_done(self):
        for does, article in (("remove_article", self.one), ("remove_all", None), ("disconnect_take_out", None), ("disconnect_keep", None)):
            answer = self.app.leave(does, article, pages=7)
            self.assertEqual((answer.status_code, answer.json()["detail"]), (409, "Something on your website changed since you looked. Look at it once more."))
            self.assertEqual(len(answer.json()["ways"]), 3, "the answer has what they need to press again")
        self.assertEqual(WebsiteJob.objects.count(), 0)

    def test_the_screen_of_one_article_has_the_other_ways_out_too(self):
        self.assertEqual(self.app.leave("disconnect_take_out", self.one, pages=3).status_code, 202)
        self.assertEqual({each["article_id"] for each in self.worker.claim()["request"]["articles"]}, {str(self.one.pk), str(self.two.pk)}, "it means the whole website")

    def test_two_that_nobody_began_with_go_together(self):
        self.app.leave("remove_article", self.one)
        self.app.leave("remove_article", self.two)
        self.assertEqual([job.state for job in self.jobs(REMOVE)], ["cancelled", "queued"])
        self.assertEqual({each["title"] for each in self.worker.claim()["request"]["articles"]}, {"How to pitch", "How to hire"})

    def test_all_of_them_come_off_and_the_website_stays_connected(self):
        self.app.leave("remove_all")
        job = self.worker.claim()
        self.assertEqual((job["request"]["all"], len(job["request"]["articles"])), (True, 2))
        self.worker.beat(job, step="Taking it off your website")
        self.assertEqual((self.app.see(self.two)["state"], self.app.leaving()["ways"], self.app.leaving()["now"]["title"]), ("removing", [], "Taking all articles off your website"))
        self.assertEqual(self.app.leave("remove_article", self.two, pages=1).status_code, 202, "it is on its way off already")
        self.worker.finish(job, "done", changes=[self.gone(self.one, self.two, page=True), {**change("setup"), "state": "waiting"}], result=self.told(self.one, self.two, articles_page="gone"))
        self.assertEqual((WebsiteJob.objects.count(), self.app.see()["website"]["state"]), (1, "ready"))
        self.assertEqual(self.app.see(self.one)["words"], "This also puts your articles page on your website.")
        self.assertEqual(self.app.leaving()["last"]["words"], "2 articles are no longer on example.test.")
        self.assertEqual([way["title"] for way in self.app.leaving()["ways"]], ["Disconnect your website"])

    def test_an_articles_page_without_an_article_comes_off_alone(self):
        WebsiteChange.objects.exclude(kind="setup").delete()
        WebsiteSetup.objects.update(facts={**WebsiteSetup.objects.get().facts, "address": "https://ada.github.io/site"})
        last = lambda: [(self.app.leaving()["last"] or {}).get(each) for each in ("title", "words")]
        went, waiting = self.gone(page=True), {**change("setup"), "state": "waiting"}
        for ends, result, changes, title, words in (
                ("cancelled", {"closed_on_github": "https://github.com/ada/site/pull/9"}, [], "Your articles page is still on your website", "This was closed on GitHub, so nothing changed on your website."),
                ("done", self.told(articles_page="theirs"), [], "Your articles page stays on your website", "There is something of your own on it."),
                ("done", self.told(articles_page="gone", opened=False), [went, waiting], "Your articles page is out of your website's code",
                 "It is no longer in your website's code, and comes back with your next article. We couldn't check it on ada.github.io/site."),
                ("done", self.told(articles_page="gone"), [], "Your articles page is off your website", "It is no longer on ada.github.io/site, and comes back with your next article.")):
            with self.subTest(title=title):
                WebsiteJob.objects.all().delete()
                queue.ask(self.website, REMOVE, about=["setup"], user=self.founder, request={"all": True, "articles": []})
                self.worker.beat(job := self.worker.claim(), step="Taking it off your website")
                self.assertEqual(self.app.leaving()["now"]["title"], "Taking your articles page off your website")
                self.worker.finish(job, ends, result=result, changes=changes)
                self.assertEqual(last(), [title, words])
        self.app.press(page=waiting["id"])
        self.turn("done", changes=[{"id": waiting["id"], "state": "live", "landed": {"seen_live_at": timezone.now().isoformat()}}])
        self.assertEqual((self.app.see()["articlesPage"]["state"], self.app.leaving()["last"]), ("live", None), "it is there again")

    def test_the_articles_page_is_being_taken_off_until_no_visitor_finds_it(self):
        page = lambda: [self.app.see()["articlesPage"][each] for each in ("state", "label", "button")]
        for article, last in ((self.two, False), (self.one, True)):
            with self.subTest(last=last):
                self.app.leave("remove_article", article)
                job = self.worker.claim()
                self.worker.beat(job, step="Taking it off your website")
                self.assertEqual(page()[:2], ["live", "Live"], "it is there until then")
                self.worker.beat(job, step="Waiting for your website to update",
                                 changes=[self.gone(article, page=last), *([{**change("setup"), "state": "waiting"}] if last else [])])
                state, label, button = page()
                self.assertEqual((state, label, button["text"], button["busy"]),
                                 ("removing", "Being taken off: waiting", "Waiting…", True) if last else ("live", "Live", "View your articles page", False))
                self.worker.finish(job, "done", result=self.told(article, articles_page="gone" if last else "stays"))
                self.assertEqual(page()[:2], ["ready", "Not published"] if last else ["live", "Live"])

    def test_what_was_on_its_way_to_the_website_does_not_go_there(self):
        three = self.written.write("How to sell")
        for everything in (False, True):
            WebsiteJob.objects.all().delete()
            self.one.version = "v2"
            self.app.press(self.one, three)
            job = self.worker.claim()
            self.worker.beat(job, step="Checking it with your newest code")
            self.app.leave("remove_all") if everything else self.app.leave("remove_article", self.one)
            self.assertFalse(self.worker.beat(job).json()["go_on"])
            self.worker.finish(job, "cancelled")
            self.assertEqual([[each["title"] for each in job.request["articles"]] for job in self.jobs() if job.state == "queued"], [] if everything else [["How to sell"]])
            self.assertEqual(len(self.jobs(REMOVE)), 1)

    def test_one_that_is_going_live_is_waited_for_and_one_that_waits_for_the_founder_is_not(self):
        for problem, first in (("", "queued"), ("press_publish_at_host", "cancelled")):
            WebsiteJob.objects.all().delete()
            self.one.version += "a"
            self.app.press(self.one)
            self.turn("needs_founder" if problem else "later", problem=problem, again_in=30, changes=[self.live(self.one, kind="article_edit")])
            self.app.leave("remove_article", self.one)
            self.assertEqual(self.jobs()[0].state, first)
            self.assertEqual(self.app.leaving(self.one)["now"]["buttons"][0]["text"], "Starting…" if problem else "Waiting…")

    def test_checks_make_way(self):
        for article, ends in ((self.one, "cancel"), (self.two, "make_way")):
            WebsiteJob.objects.all().delete()
            queue.ask(self.website, "check", about=[f"{article.pk}:v9"])
            self.worker.claim()
            self.app.leave("remove_article", self.one)
            self.assertEqual(self.jobs("check")[0].stop, ends)

    # --- when it can't go on

    def test_the_founder_reads_one_reason_and_what_to_press(self):
        link = "https://github.com/ada/site/pull/9"
        for problem, state, merged, words, button, other in (
                ("needs_review_on_github", "needs_founder", False, "wants a review", "Open on GitHub", "Keep it on your website"),
                ("reconnect_github", "needs_founder", False, "so we can't take anything out of it", "Connect GitHub", "Keep it on your website"),
                ("choose_website", "needs_founder", False, "can't find your website's code where it was on GitHub", "Choose your website", "Try again"),
                ("press_publish_at_host", "needs_founder", True, "It is out of your code. Vercel shows your website without it once", "Open Vercel", None),
                ("publish_it_yourself", "needs_founder", True, "visitors can still open it. If you usually publish your website yourself", "Open Vercel", None),
                ("site_does_not_build", "needs_founder", True, "visitors still see your website as it was", "See what Vercel says", None),
                ("host_refused", "needs_founder", False, "doesn't accept changes", "Open Vercel", "Try again"),
                ("host_is_full", "needs_founder", True, "without it as soon as Vercel takes more", "Open Vercel", "Try again"),
                ("host_could_not_build", "needs_us", False, "couldn't build your website without it, so it is still there", None, None),
                ("not_seen_live", "needs_us", True, "visitors can still open it", None, None), ("our_machine", "needs_us", False, "wrong on our side", "Try again", None)):
            WebsiteJob.objects.all().delete()
            self.app.leave("remove_article", self.one)
            self.turn(state, problem=problem, link=link, result={"merged": True} if merged else {})
            now = self.app.see(self.one)
            self.assertIn(words, now["words"], problem)
            self.assertEqual((now["button"] and now["button"]["text"], now["other"] and now["other"]["text"] if other != None or state == "needs_founder" else None), (button, other), problem)
            buttons = [each["text"] for each in self.app.leaving(self.one)["now"]["buttons"] if each["does"] != "link" or each["text"] != "View article"]
            self.assertEqual("Leave it there" in buttons, not merged, problem)
            with patch("website_adapter.publishing.may_publish", return_value=False):
                pressable = [each["does"] for each in (self.app.see(self.one)["button"], self.app.see(self.one)["other"]) if each]
            self.assertTrue(set(pressable) <= {"link", "reconnect_github", "choose_website"}, "who may not publish may only open something")

    def test_another_go_and_the_next_article_joins_what_waits(self):
        self.app.leave("remove_article", self.one)
        self.turn("needs_founder", problem="needs_review_on_github", again_in=3600)
        self.app.leave("remove_article", self.one, pages=1)
        self.assertEqual([(job.state, job.problem) for job in self.jobs(REMOVE)], [("queued", "")])
        self.turn("needs_founder", problem="needs_review_on_github", again_in=3600)
        self.app.leave("remove_article", self.two)
        self.assertEqual([job.state for job in self.jobs(REMOVE)], ["cancelled", "queued"])
        self.assertEqual(len(self.jobs(REMOVE)[1].about), 2, "one thing to approve on GitHub, and not two")

    def test_changing_their_mind(self):
        self.app.leave("remove_article", self.one)
        self.assertEqual(self.app.leave("stay", self.one).status_code, 202)
        self.assertEqual(self.jobs(REMOVE)[0].state, "cancelled", "nobody had begun")
        self.app.leave("remove_article", self.one)
        self.worker.beat(job := self.worker.claim(), step="Taking it off your website")
        self.assertIn("right now", self.app.leave("stay", self.one).json()["detail"])
        self.worker.finish(job, "needs_founder", problem="needs_review_on_github", again_in=3600)
        self.assertEqual(self.app.leave("stay", self.one).json()["now"]["buttons"][0]["step"], "Leaving your website as it is")
        self.assertTrue(self.turn("cancelled", result={"stayed": True})["request"]["stay"], "a worker takes back what is at GitHub")
        self.assertEqual((self.app.see(self.one)["state"], self.app.leaving()["last"]), ("live", None))
        self.assertEqual(self.app.leave("stay", self.one).json()["detail"], "This has ended already.")
        self.app.leave("remove_article", self.one)
        self.turn("needs_founder", problem="press_publish_at_host", result={"merged": True})
        self.assertIn("out of your code already", self.app.leave("stay", self.one).json()["detail"])

    def test_changing_their_mind_twice(self):
        self.app.leave("remove_article", self.one)
        self.turn("needs_founder", problem="needs_review_on_github", again_in=3600)
        self.app.leave("stay", self.one)
        self.app.leave("remove_article", self.one, pages=1)
        self.assertEqual([job.state for job in self.jobs(REMOVE)], ["cancelled", "queued"])
        self.assertNotIn("stay", self.worker.claim()["request"])

    def test_keeping_one_of_several(self):
        self.app.leave("remove_all")
        self.turn("needs_founder", problem="needs_review_on_github", again_in=3600)
        self.assertEqual(self.app.see(self.one)["other"]["does"], "stay")
        self.app.leave("stay", self.one)
        job = self.worker.claim()
        self.assertEqual(([each["title"] for each in job["request"]["articles"]], "all" in job["request"]), (["How to hire"], False))
        self.assertEqual((self.app.see(self.one)["state"], self.app.see(self.two)["state"]), ("live", "removing"))

    def test_closed_on_github(self):
        self.app.leave("remove_article", self.one)
        self.turn("cancelled", result={"closed_on_github": "https://github.com/ada/site/pull/9"})
        self.assertEqual((self.app.leaving()["last"]["title"], self.app.leaving()["last"]["words"], self.app.see(self.one)["state"]),
                         ("Your article is still on your website", "This was closed on GitHub, so nothing changed on your website.", "live"))

    # --- what is left

    def test_what_the_founder_may_want_to_look_at(self):
        self.app.leave("remove_article", self.one)
        self.turn("done", changes=[self.gone(self.one)], result=self.told(
            self.one, articles_page="theirs", still_named=[{"path": "app/page.tsx", "line": 12, "words": "Read How to pitch"}], by_hand=[{"path": "public/feed.xml", "words": "Made by your own script"}],
            went=[{"path": "tests/articles.test.ts"}], edited=[{"path": "components/Header.tsx"}]))
        WebsiteJob.objects.update(ended_at=timezone.now() - timedelta(days=3))
        last = self.app.leaving()["last"]
        self.assertEqual(last["words"], "How to pitch is no longer on example.test. Your articles page stays, because there is something of your own on it.")
        self.assertEqual(last["notes"], [
            {"title": "Your own pages still speak of something that is gone", "items": [{"path": "app/page.tsx", "line": 12, "words": "Read How to pitch", "link": ""}]},
            {"title": "Good to know", "items": [{"path": "public/feed.xml", "line": None, "words": "Made by your own script", "link": ""}]},
            {"title": "These files went too, because they were there for nothing else. The history on GitHub still has them.",
             "items": [{"path": "tests/articles.test.ts", "line": None, "words": "", "link": ""}]},
            {"title": "You had changed what MLAI had added here, and that went too. The history on GitHub still has it.",       # Their header itself didn't.
             "items": [{"path": "components/Header.tsx", "line": None, "words": "", "link": ""}]}])
        WebsiteJob.objects.update(ended_at=timezone.now() - timedelta(days=15))
        self.assertIsNone(self.app.leaving()["last"])
        WebsiteJob.objects.update(ended_at=timezone.now() - timedelta(hours=2), result=self.told(self.one))
        self.assertIsNone(self.app.leaving()["last"], "with nothing left to do it is old news soon")

    def test_what_nobody_saw_is_not_said_to_be_off_the_website(self):
        self.app.leave("remove_article", self.one)
        self.turn("done", changes=[self.gone(self.one)], result=self.told(self.one, opened=False))
        code = "How to pitch is no longer in your website's code. "
        for facts, words in (({}, ""), ({"host": "lovable", "publishes_by_hand": True}, "Lovable shows the change once you press Publish there. ")):
            WebsiteSetup.objects.filter(pk=self.website.pk).update(facts=facts)
            last = self.app.leaving()["last"]
            self.assertEqual((last["title"], last["words"]), ("Your article is out of your website's code", f"{code}{words}We couldn't check it on example.test."))
        WebsiteJob.objects.update(result=self.told(self.one, opened=False, pull_request=""))
        self.assertEqual(self.app.leaving()["last"]["words"], "How to pitch is no longer on example.test.", "they had taken it out themselves before")

    def test_an_article_that_is_back_on_the_website_is_not_said_to_be_off(self):
        self.app.leave("remove_all")
        self.turn("done", changes=[self.gone(self.one, self.two, page=True)], result=self.told(self.one, self.two, articles_page="gone"))
        self.assertEqual(self.app.leaving()["last"]["words"], "2 articles are no longer on example.test.")
        self.record(self.live(self.one))
        last = self.app.leaving()["last"]
        self.assertEqual((last["title"], last["words"]), ("Your article is off your website", "How to hire is no longer on example.test."))
        self.record(self.live(self.two))
        self.assertIsNone(self.app.leaving()["last"])

    def test_an_older_one_says_nothing_while_the_next_is_on_its_way(self):
        """On a founder's screen the article was off their website while we still waited for that."""
        self.app.leave("remove_article", self.one)
        self.turn("done", changes=[self.gone(self.one)], result=self.told(self.one))
        self.record(again := self.live(self.one))
        self.app.leave("disconnect_take_out")
        self.worker.beat(job := self.worker.claim(), step="Waiting for your website to update", changes=[
            change("removal", article_id="", state="live", takes_out=[again["id"], self.rows[str(self.two.pk)], self.page["id"]])])
        seen = self.app.leaving()
        self.assertEqual((seen["now"]["title"], seen["last"]), ("Disconnecting your website", None))
        self.worker.finish(job, "done", result=self.told(self.one, self.two, articles_page="gone"))
        self.assertEqual(self.app.leaving()["last"]["title"], "Your website is disconnected")

    # --- who may

    def test_the_team_may_take_an_article_off_and_only_the_owner_may_do_the_rest(self):
        with patch.object(leaving, "user_may_use_organization", return_value=False):
            seen = self.app.leaving(self.one)
            self.assertEqual((seen["ways"], seen["article"]["does"], seen["last"]), ([], "remove_article", None))
            for does in ("remove_all", "disconnect_keep", "disconnect_take_out", "stay"):
                self.assertEqual((self.app.leave(does, pages=0).status_code, WebsiteJob.objects.count()), (403, 0), does)
            self.assertEqual(self.app.leave("remove_article", self.one).status_code, 202)
            self.assertEqual(self.app.leave("stay", self.one).status_code, 202)
            with patch.object(leaving, "may_publish", return_value=False):
                self.assertEqual((self.app.leaving(self.one)["article"], self.app.leave("remove_article", self.one, pages=1).status_code), (None, 403))
        self.app.leave("remove_all")
        self.turn("needs_founder", problem="needs_review_on_github")
        self.assertTrue(self.app.leaving()["now"]["buttons"])
        with patch.object(leaving, "user_may_use_organization", return_value=False):
            self.assertEqual(self.app.leaving()["now"]["buttons"], [])
            self.assertEqual(self.app.leave("stay", self.one).status_code, 403, "that was the owner's press")

    def test_strangers_and_nonsense(self):
        stranger = founder()
        website(stranger)
        app = App(stranger, VibeRaisingCompany.objects.get(profile__user=stranger))
        self.assertEqual(app.leave("remove_all", pages=3, company=self.company).status_code, 404)
        for wrong in ({}, {"does": "everything", "pages": 1}, {"does": "remove_all"}, {"does": "remove_all", "pages": "3"}, {"does": "remove_all", "pages": True},
                      {"does": "remove_article", "pages": 1}, {"does": "remove_article", "article": "x", "pages": 1}):
            self.assertEqual(self.app.http.post("/api/v1/my-startup/leaving", {"company_id": str(self.company.pk), **wrong}, format="json").status_code, 400, wrong)
        self.assertEqual(self.app.leave("remove_article", SimpleNamespace(pk=self.website.pk), pages=1).json()["detail"], "This article isn't on your website.")
        self.assertEqual(WebsiteJob.objects.count(), 0)


@override_settings(ROO_API_KEY=KEY)
class Disconnecting(_OnTheirWebsite, TestCase):
    """The end of a connection."""

    def setUp(self):
        self.begin()
        # A founder's own keys to GitHub, as the older setup saved them.
        OrganizationContentConfig.objects.update(github_token_encrypted="theirs", github_refresh_token_encrypted="theirs")

    def connection(self):
        return WebsiteConnection.objects.get(pk=self.website.pk)

    def lose_access(self):
        """The founder takes our app out of their account on GitHub."""
        website_adapter.heard_from_github("installation", {"action": "deleted", "installation": {"id": 123}})

    def test_keeping_the_articles(self):
        self.record(change("article_edit", article_id=str(self.one.pk), article_version="v2"))
        self.assertEqual(self.app.leave("disconnect_keep").json()["now"]["title"], "Disconnecting your website")
        self.assertEqual((self.app.see()["website"]["state"], self.app.press(self.two).status_code), ("leaving", 409))
        job = self.worker.claim()
        self.assertEqual((job["kind"], job["request"]["keep_articles"]), ("disconnect", True))
        self.worker.finish(job, "done", result={"kept": 2})
        self.assert_disconnected()
        self.assertEqual({(row.kind, row.state) for row in WebsiteChange.objects.all()}, {("setup", "live"), ("article", "live"), ("article_edit", "dropped")},
                         "the list stays, or nobody could ever take them out")
        seen = self.app.see(self.one)
        self.assertEqual((seen["label"], seen["liveVersion"], self.app.leaving(self.one)["article"]), ("Live", "", None), "we can't take it off any more")
        self.assertFalse(publishing.holds(self.website.organization, str(self.one.pk)), "so the founder can delete it here")
        last = self.app.leaving()["last"]
        self.assertEqual((last["title"], [(each["does"], each["link"]) for each in last["buttons"]]),
                         ("Your website is disconnected", [("by_hand", ""), ("link", "https://github.com/settings/installations/123")]))
        self.assertTrue(last["words"].startswith("Your 2 articles stay on example.test, in your own code. To take them out later, connect your website again, or do it "
                                                 "yourself. MLAI no longer opens your code."), last["words"])
        WebsiteJob.objects.update(ended_at=timezone.now() - timedelta(days=400))
        self.assertEqual(self.app.leaving()["last"], last, "for as long as it is so")

    def assert_disconnected(self):
        connection, config = self.connection(), OrganizationContentConfig.objects.get()
        setup = WebsiteSetup.objects.get()
        self.assertEqual((connection.state, config.github_token_encrypted, config.github_refresh_token_encrypted), ("disconnected", "", ""))
        self.assertEqual((setup.facts, setup.method, setup.method_version, setup.notes), ({}, {}, 0, ""), "connecting again starts clean")
        self.assertTrue(website_adapter.on_new_path(connection))
        self.assertEqual((self.app.see()["website"]["state"], self.app.leaving()["ways"], self.app.leaving()["now"]), ("not_connected", [], None))
        self.assertEqual((self.app.see(self.one)["button"]["does"], self.app.leave("disconnect_keep").status_code), ("link", 409))
        self.assertIsNone(self.worker.claim())

    def test_taking_everything_out(self):
        self.app.leave("disconnect_take_out")
        self.worker.beat(job := self.worker.claim(), step="Checking your website without it")
        self.assertEqual((job["request"]["keep_articles"], len(job["request"]["articles"]), self.connection().state), (False, 2, "connected"), "our access goes last")
        self.assertEqual(self.app.leaving()["now"]["buttons"][0]["step"], "Checking your website without it")
        self.worker.finish(job, "done", changes=[self.gone(self.one, self.two, page=True)], result=self.told(self.one, self.two, still_shown="press_publish_at_host", host="lovable"))
        self.assertEqual(self.app.see(self.one)["button"]["does"], "connect")
        last = self.app.leaving()["last"]
        self.assertTrue(last["words"].startswith("All that MLAI had added is out of your code. Lovable shows your website without it once you press Publish there. MLAI no"), last["words"])
        self.assertEqual([each["text"] for each in last["buttons"]], ["See the change on GitHub", "Open GitHub"])

    def test_a_website_that_is_connected_again_is_not_called_disconnected(self):
        self.app.leave("disconnect_take_out")
        self.turn("done", changes=[self.gone(self.one, self.two, page=True)], result=self.told(self.one, self.two))
        self.assertEqual(self.app.leaving()["last"]["title"], "Your website is disconnected")
        connecting.linked_again(self.connection(), self.founder, branch="main")
        self.assertEqual((self.app.website()["title"], self.app.leaving()["last"]), ("We are getting your website ready", None), "not even a minute later")

    def test_a_founder_who_waits_can_still_just_leave_or_stay(self):
        self.app.leave("disconnect_take_out")
        self.turn("needs_founder", problem="reconnect_github", again_in=3600)
        now = self.app.leaving()["now"]
        self.assertEqual([(each["text"], each["does"]) for each in now["buttons"]],
                         [("Connect GitHub", "reconnect_github"), ("Disconnect and keep your articles", "disconnect_keep"), ("Take it out yourself", "by_hand"),
                          ("Stay connected", "stay")])
        self.assertIn("so we can't take anything out of it", now["words"])
        self.app.leave("stay")
        self.turn("cancelled", result={"stayed": True})
        self.assertEqual((self.connection().state, self.app.see(self.one)["state"], len(self.app.leaving()["ways"])), ("connected", "live", 3))
        self.app.leave("disconnect_take_out")
        self.turn("needs_us", problem="our_machine")
        self.assertEqual([(each["text"], each["does"]) for each in self.app.leaving()["now"]["buttons"]],
                         [("Try again", "disconnect_take_out"), ("Disconnect and keep your articles", "disconnect_keep"), ("Stay connected", "stay")])
        self.app.leave("disconnect_keep")
        self.turn("done", result={"kept": 2})
        self.assert_disconnected()

    def test_whoever_wants_them_out_after_all_gets_that(self):
        self.app.leave("disconnect_keep")
        keeping = self.worker.claim()
        self.assertEqual(self.app.leave("disconnect_take_out", pages=3).status_code, 202)
        self.worker.finish(keeping, "done", result={"kept": 2})
        self.assertEqual(self.connection().state, "connected")
        self.assertFalse(self.turn("done", changes=[self.gone(self.one, self.two, page=True)], result=self.told(self.one, self.two))["request"]["keep_articles"])
        self.assertEqual(self.connection().state, "disconnected")

    def test_all_other_work_there_ends(self):
        self.app.press(three := self.written.write("How to sell"))
        self.app.leave("disconnect_take_out")
        self.assertEqual((self.jobs()[0].state, self.app.press(three).status_code), ("cancelled", 409))

    def test_whoever_keeps_the_articles_needs_nobody_of_ours(self):
        def pressed(ago):
            WebsiteJob.objects.filter(kind=DISCONNECT).update(created_at=timezone.now() - timedelta(minutes=ago))
            return leaving.sweep()["ended"], self.connection().state

        self.app.press(self.written.write("How to sell"))
        self.worker.claim()
        self.app.leave("disconnect_take_out")
        self.assertEqual(pressed(60), (0, "connected"), "nobody can take it out but a worker")
        self.app.leave("disconnect_keep", pages=0)
        self.assertEqual((pressed(5), pressed(11)), ((0, "connected"), (0, "connected")), "a worker is still at work there")
        later(minutes=4)
        self.assertEqual(pressed(11), (1, "disconnected"))
        self.assertEqual((WebsiteJob.objects.filter(kind=DISCONNECT, state="done").get().result, leaving.sweep()["ended"]), ({"kept": 2}, 0))
        self.assert_disconnected()

    def test_one_that_fails_stops_no_other(self):
        self.app.leave("disconnect_keep")
        WebsiteJob.objects.update(created_at=timezone.now() - timedelta(minutes=11))
        with patch.object(ending, "end", side_effect=RuntimeError), self.assertLogs(leaving.logger, "ERROR"):
            self.assertEqual(leaving.sweep(), {"status": "completed", "ended": 0})
        self.assertEqual(self.connection().state, "connected", "all of it, or nothing")
        later(minutes=4)
        self.assertEqual(leaving.sweep()["ended"], 1)

    # --- other ways a connection ends

    def test_another_website_that_they_chose(self):
        research = self.daily_research()
        queue.ask(self.website, "check", about=["another:v1"])
        ending.let_go(self.connection())
        setup = WebsiteSetup.objects.get()
        self.assertEqual((self.connection().state, setup.facts, setup.method_version, queue.unfinished(self.website)), ("disconnected", {}, 0, []))
        self.assertEqual(WebsiteChange.objects.filter(state="live").count(), 3)
        self.assertEqual(self.researches(research), (True, "active"), "it goes on for the other one")

    def test_a_startup_that_is_deleted(self):
        """All that we know goes at once. The pictures go when our storage answers, and until then an empty row says so."""
        self.look()
        self.storage.files.append(another := "website-adapter/another/website/home.jpg")
        self.app.leave("remove_all")
        job = self.worker.claim()
        website_adapter.startup_deleted(self.website.organization)
        self.assertFalse(WebsiteChange.objects.exists() or WebsiteJob.objects.exists() or WebsiteSetup.objects.exists())
        self.assertEqual({self.worker.beat(job).status_code, self.worker.finish(job, "done", result=self.told(self.one, self.two)).status_code}, {409}, "whoever is at work there stops")
        self.storage.away = True
        with self.assertLogs(leaving.logger, "ERROR"):
            leaving.sweep()
        self.assertEqual((len(self.storage.files), self.connection().state, self.connection().github_repo), (6, "disconnected", ""))
        self.storage.away = False
        leaving.sweep()
        self.assertEqual((self.storage.files, WebsiteConnection.objects.exists()), ([another], False))

    def test_losing_access_on_github_forgets_nothing(self):
        research = self.daily_research()
        waiting = queue.ask(self.website, "check", about=["another:v1"])
        self.lose_access()
        waiting.refresh_from_db()
        self.assertEqual((self.connection().state, WebsiteSetup.objects.get().method_version, waiting.state), ("revoked", 1, "queued"))
        self.assertEqual(self.researches(research), (True, "active"))
        self.assertEqual([way["does"] for way in self.app.leaving()["ways"]], ["remove_all", "disconnect_keep", "disconnect_take_out"], "they can still leave")
        self.app.leave("disconnect_keep")
        self.turn("done", result={"kept": 2})
        self.assert_disconnected_after_revoke()

    def assert_disconnected_after_revoke(self):
        self.assertEqual((self.connection().state, WebsiteSetup.objects.get().facts), ("disconnected", {}))

    def test_a_startup_that_has_another_website_by_now(self):
        research = self.daily_research()
        self.app.leave("disconnect_keep")
        job = self.worker.claim()
        other = WebsiteConnection.objects.create(organization=self.website.organization, github_repo="ada/other", repository_id=43)
        OrganizationContentConfig.objects.update(website_connection=other)
        self.assertEqual(self.worker.finish(job, "done", result={"kept": 2}).status_code, 200)
        self.assertEqual((self.connection().state, WebsiteConnection.objects.get(pk=other.pk).state), ("disconnected", "connected"))
        self.assertEqual(self.researches(research), (True, "active"), "it goes on for the other one")

    def test_the_same_code_under_another_address_brings_its_list_along(self):
        def connect(**values):
            return WebsiteConnection.objects.create(**{"organization": self.website.organization, "repository_id": 42, "github_repo": "ada/site", "branch": "main", **values})

        numbers = [row.number for row in WebsiteChange.objects.order_by("number")]
        for other in ({"repository_id": 43}, {"repository_id": None}):
            self.assertEqual(ending.follow(connect(**other)), 0, other)
        there = connect(site_url="https://new.example.test")
        self.assertEqual((ending.follow(there), ending.follow(there)), (3, 0))
        self.assertEqual([row.number for row in there.website_changes.order_by("number")], numbers)

    # --- the pictures that were kept of their website

    def look(self):
        """A connect and a check that went well, each with its pictures, and one that nobody could finish."""
        def kept(job, *names):
            there = [f"{files.folder_of(job)}{name}.jpg" for name in names]
            self.storage.files += there
            return [{"page": "/blog", "width": "computer", "address": address} for address in there]

        connect = queue.ask(self.website, "connect")
        self.turn("done", result={"articles_at": "/blog", "pictures": kept(connect, "home", "blog")})
        check = queue.ask(self.website, "check", about=["another:v1"])
        row = change("article_edit", article_id=str(self.one.pk), article_version="v2",
                     check={"passed": True, "remarks": ["A long line"], "pictures": kept(check, "article"), "pages": kept(check, "article-page")})
        self.turn("done", changes=[row], result={"pictures": row["check"]["pictures"]})
        kept(queue.ask(self.website, "check", about=["another:v2"]), "half-done")
        self.turn("cancelled")
        return WebsiteJob.objects.filter(pk=connect.pk), WebsiteChange.objects.filter(pk=row["id"])

    def disconnected(self):
        self.app.leave("disconnect_keep")
        self.turn("done", result={"kept": 2})

    def test_the_pictures_of_their_website_go_when_they_leave(self):
        self.storage.files = [another := "website-adapter/another/website/home.jpg"]
        connect, row = self.look()
        leaving.sweep()
        self.assertEqual((len(self.storage.files), self.storage.asked), (6, 0), "while they are connected they look at them")
        self.disconnected()
        self.assertEqual(tell.sweep()["ended"], 0)
        self.assertEqual((self.storage.files, connect.get().result), ([another], {"articles_at": "/blog"}))
        self.assertEqual(row.get().checked, {"passed": True, "remarks": ["A long line"]}, "the list of changes itself stays")
        asked = self.storage.asked
        leaving.sweep()
        self.assertEqual((self.storage.asked, WebsiteJob.objects.get(kind=DISCONNECT).result), (asked, {"kept": 2}))

    def test_the_pictures_wait_for_our_storage_and_not_the_founder(self):
        connect, row = self.look()
        self.disconnected()
        self.storage.away = True
        with self.assertLogs(leaving.logger, "ERROR") as logs:
            self.assertEqual(leaving.sweep(), {"status": "completed", "ended": 0})
        self.assertEqual((len(logs.records), len(self.storage.files), len(row.get().checked["pictures"])), (1, 5, 1), "said once, and nothing is half gone")
        self.storage.away = False
        with patch.object(ending.tidy_up, "__defaults__", (1,)):
            leaving.sweep()
        self.assertEqual((len(self.storage.files), "pictures" in connect.get().result, len(row.get().checked["pictures"])), (3, False, 1), "a few at a time")
        WebsiteConnection.objects.update(state="connected")
        leaving.sweep()
        self.assertEqual(len(self.storage.files), 3, "they are back, and keep what is still there")

    def test_the_pictures_go_from_a_list_that_moved_on(self):
        _, row = self.look()
        self.disconnected()
        there = WebsiteConnection.objects.create(organization=self.website.organization, repository_id=42, github_repo="ada/site", branch="main")
        ending.follow(there)
        leaving.sweep()
        self.assertEqual((row.get().connection_id, row.get().checked, self.storage.files), (there.pk, {"passed": True, "remarks": ["A long line"]}, []))

    def test_losing_access_on_github_keeps_the_pictures(self):
        self.look()
        self.lose_access()
        leaving.sweep()
        self.assertEqual(len(self.storage.files), 5)
        website_adapter.startup_deleted(self.website.organization)
        leaving.sweep()
        self.assertEqual(self.storage.files, [], "the startup is gone")

    def test_staying_after_all_while_no_worker_is_there(self):
        self.app.leave("disconnect_keep")
        self.turn("needs_us", problem="our_machine")
        self.assertEqual([each["text"] for each in self.app.leaving()["now"]["buttons"]], ["Try again", "Stay connected"])
        self.app.leave("stay")
        WebsiteJob.objects.update(created_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual((leaving.sweep()["ended"], self.connection().state, self.app.leaving()["now"]), (0, "connected", None))

    # --- what they pay for

    def daily_research(self):
        """Every day MLAI looks for what they could write about, and sends them the topics."""
        OrganizationContentConfig.objects.update(daily_discovery_enabled=True)
        channel = NotificationChannel.objects.create(organization=self.website.organization, user=self.founder, channel_type="email", route_id="ada@example.test", consent_state="active")
        return ResearchAutomation.objects.create(organization=self.website.organization, user=self.founder, notification_channel=channel)

    def researches(self, automation):
        automation.refresh_from_db()
        return OrganizationContentConfig.objects.get().daily_discovery_enabled, automation.status

    def test_daily_research_stops_with_the_website(self):
        research = self.daily_research()
        self.app.leave("disconnect_keep")
        self.assertEqual(self.researches(research), (True, "active"), "the press alone ends nothing")
        self.turn("done", result={"kept": 2})
        self.assertEqual(self.researches(research), (False, "paused"))

    def test_an_article_that_is_being_written_is_finished(self):
        """It is kept in MLAI Chat, and needs no website."""
        run = ContentFactoryRun.objects.create(run_id="run-1", organization=self.website.organization, workflow="article_generation", status="running",
                                               run_request={"saved_article": True, "delivery_mode": "content_only", "delivery_mode_confirmed": True})
        self.app.leave("disconnect_keep")
        self.turn("done", result={"kept": 2})
        run.refresh_from_db()
        self.assertEqual(run.status, "running")

    @skipUnlessDBFeature("has_select_for_no_key_update")
    def test_the_end_and_a_report_of_the_writer_do_not_wait_for_each_other(self):
        """The writer reports on a run while its website goes, and each report adds rows that belong to the startup."""
        self.app.leave("disconnect_keep")
        job = self.worker.claim()
        with CaptureQueriesContext(database) as asked, self.captureOnCommitCallbacks(execute=True):
            self.worker.finish(job, "done", result={"kept": 2})
        locks = {(model.__name__, query["sql"].rsplit(" FOR ", 1)[1].split(" OF ")[0]) for query in asked for model in (Organization, WebsiteConnection)
                 if f'FROM "{model._meta.db_table}"' in query["sql"] and " FOR " in query["sql"]}
        self.assertEqual(locks, {("Organization", "NO KEY UPDATE"), ("WebsiteConnection", "NO KEY UPDATE")})
        self.assertEqual(self.connection().state, "disconnected")


@override_settings(ROO_API_KEY=KEY)
class ByYourself(_Startup, TestCase):
    """Taking it out without us, from the same list."""

    BEFORE = "import Link from 'next/link'\nexport const links = [\n  ['/', 'Home'],\n]\n"
    MENU = BEFORE.replace("]\n", "  ['/blog', 'Blog'],\n]\n").replace("import Link", "import { cache } from 'react'\nimport Link")

    def setUp(self):
        self.begin()
        names: dict[str, bytes] = {}

        def side(name, data):
            names[name] = data
            return {"sha": name, "mode": "100644"}

        def added(path, name, data, text=True):
            return {"path": path, "before": None, "after": side(name, data), "text": text}

        def entry(kind, address, files, **values):
            shas = {each["sha"] for file in files for each in (file["before"], file["after"]) if each}
            return change(kind, state="live", made={"base_commit": "c0", "addresses": [address], "files": files},
                          contents=packed(**{sha: names[sha] for sha in shas}), **values)

        page = entry("setup", "/blog", [{"path": "app/menu.ts", "before": side("m0", self.BEFORE.encode()), "after": side("m1", self.MENU.encode()), "text": True},
                               added("content/list.json", "l0", b"[\n]\n"),
                               {"path": "public/logo.png", "before": side("p0", b"\x89old"), "after": side("p1", b"\x89new"), "text": False}])
        first = entry("article", "/blog/how-to-pitch", [added("content/how-to-pitch.md", "a1", b"# How to pitch\n"), added("public/pitch.webp", "w1", b"\x89webp", text=False),
                                  {"path": "content/list.json", "before": side("l0", b"[\n]\n"), "after": side("l1", b"[\n\"one\"\n]\n"), "text": True}], article_id=str(self.one.pk))
        self.record(page, first)
        self.lines = [line for line in self.MENU.splitlines() if line not in self.BEFORE.splitlines()]

    def test_it_names_exactly_what_we_added(self):
        answer = self.app.http.get("/api/v1/my-startup/leaving/by-hand", {"company_id": str(self.company.pk)}).json()
        self.assertEqual(answer["name"], "take-out-mlai.md")
        text = answer["text"]
        self.assertTrue(text.startswith("# Take out what MLAI added to ada/site\n\nThis takes out 1 article and your articles page."), text)
        gone, back, changed, links, _ = (part.partition("\n")[2] for part in text.split("\n## ")[1:])
        self.assertEqual(gone.strip().splitlines(), ["- `content/how-to-pitch.md`", "- `content/list.json`", "- `public/pitch.webp`"])
        self.assertEqual(back.strip(), "- `public/logo.png` ([as it was](https://github.com/ada/site/blob/c0/public/logo.png))")
        self.assertEqual(links.strip().splitlines(), ["- `/blog`", "- `/blog/how-to-pitch`"])
        self.assertEqual([line for line in changed.splitlines() if line in self.MENU.splitlines()], self.lines)
        self.assertEqual(self.taken_out(changed), self.BEFORE)

    def taken_out(self, changed):
        """What somebody has who does what it says."""
        menu = self.MENU.splitlines()
        for number, line in ((int(part.split(")")[0]), part.split("```")[1].strip("\n")) for part in changed.split("(near line ")[1:]):
            self.assertEqual(menu[number - 1], line)
            menu[number - 1] = None
        return "\n".join(line for line in menu if line is not None) + "\n"

    def test_only_for_the_owner_and_only_when_there_is_something(self):
        where = "/api/v1/my-startup/leaving/by-hand"
        with patch.object(leaving, "user_may_use_organization", return_value=False):
            self.assertEqual(self.app.http.get(where, {"company_id": str(self.company.pk)}).status_code, 403)
        WebsiteChange.objects.all().delete()
        self.assertEqual(self.app.http.get(where, {"company_id": str(self.company.pk)}).status_code, 404)


@override_settings(ROO_API_KEY=KEY, MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True, COMMUNITY_CHAT_FRONTEND_URL="https://chat.mlai.au")
class Afterwards(_OnTheirWebsite, TestCase):
    """What people hear who closed the app after their press."""

    def setUp(self):
        self.begin()

    def letters(self):
        for _ in range(2):
            self.assertEqual(tell.sweep()["status"], "completed")
        written = OrganizationContentConfig.objects.get(organization=self.website.organization).pillar_strategy or {}
        letters = [each for each in (written.get("founder_notices") or {}).get("outbox", {}).values() if each["channel"] == "email"]
        return [(each["subject"], each["body"]) for each in sorted(letters, key=lambda letter: letter["at"])]

    def test_each_is_told_once(self):
        self.app.leave("remove_article", self.one)
        self.turn("needs_founder", problem="needs_review_on_github", again_in=0)
        [(subject, body)] = self.letters()
        self.assertEqual(subject, "Your article is still on your website")
        self.turn("done", changes=[self.gone(self.one)], result=self.told(self.one, still_named=[{"path": "a", "line": 1, "words": "b"}]))
        self.assertEqual(self.letters()[1:], [("Your article is off your website", "How to pitch is no longer on example.test. Something in your own pages may need a look: MLAI shows you where.")])
        self.app.leave("disconnect_keep")
        self.turn("done", result={"kept": 1})
        self.assertEqual(self.letters()[2:], [("Your website is disconnected", "Your article stays on example.test, in your own code.")])

    def test_two_that_ended_in_the_same_minute_are_told_in_that_order(self):
        self.app.leave("remove_article", self.one)
        self.turn("done", changes=[self.gone(self.one)], result=self.told(self.one))
        self.app.leave("disconnect_keep")
        self.turn("done", result={"kept": 1})
        WebsiteJob.objects.filter(kind="remove").update(told="")       # That writes its row anew, so that the database gives it last.
        self.assertEqual([subject for subject, _ in self.letters()], ["Your article is off your website", "Your website is disconnected"])

    def test_one_that_was_closed_on_github_and_one_they_called_off(self):
        self.app.leave("remove_all")
        self.turn("cancelled", result={"closed_on_github": "https://github.com/ada/site/pull/9"})
        self.assertEqual(self.letters(), [("Your articles are still on your website", "This was closed on GitHub, so nothing changed on your website.")])
        self.app.leave("disconnect_take_out")
        self.turn("cancelled", result={"stayed": True})
        self.assertEqual(len(self.letters()), 1)

    def test_letters_about_all_of_them_and_about_the_page_alone(self):
        for articles, waits, over in ((2, "Your articles are still on your website", ("Your articles are off your website", "2 articles are no longer on ada.github.io/site.")),
                                      (0, "Your articles page is still on your website", (
                                          "Your articles page is off your website", "It is no longer on ada.github.io/site, and comes back with your next article."))):
            with self.subTest(articles=articles):
                WebsiteChange.objects.exclude(kind="setup").delete() if not articles else None
                WebsiteSetup.objects.update(facts={**WebsiteSetup.objects.get().facts, "address": "https://ada.github.io/site"})
                before = len(self.letters())
                queue.ask(self.website, REMOVE, about=["setup"], user=self.founder, request={"all": True, "articles": [{"article_id": str(each.pk)} for each in (self.one, self.two)[:articles]]})
                self.turn("needs_founder", problem="needs_review_on_github", again_in=0)
                self.turn("done", result=self.told(*(self.one, self.two)[:articles], articles_page="gone"))
                self.assertEqual([subject for subject, _ in self.letters()[before:]], [over[0]], "one that is over needs no letter that it waits")
                self.assertEqual(self.letters()[-1], over)
                self.assertEqual(ways_out.still_there(WebsiteJob.objects.filter(kind=REMOVE).latest("created_at")), waits)


@override_settings(ROO_API_KEY=KEY)
class ManyAtOnce(_OnTheirWebsite, TransactionTestCase):
    def test_everybody_presses_while_a_worker_ends_it(self):
        self.begin()
        self.app.leave("disconnect_keep")
        job = self.worker.claim()

        def at_once(what):
            try:
                return what().status_code
            finally:
                database.close()

        presses = [lambda: self.worker.finish(job, "done", result={"kept": 2}), lambda: self.app.leave("disconnect_keep", pages=0), lambda: self.app.leave("remove_all", pages=3),
                   lambda: self.app.press(self.one), lambda: self.app.leave("disconnect_keep", pages=0)]
        with ThreadPoolExecutor(len(presses)) as pool:
            ended, *others = pool.map(at_once, presses)
        self.assertEqual(ended, 200)
        self.assertTrue(set(others) <= {202, 409}, others)
        self.assertEqual((WebsiteConnection.objects.get(pk=self.website.pk).state, WebsiteJob.objects.exclude(state="done").count()), ("disconnected", 0))

    def test_the_same_press_on_several_devices_is_one_job(self):
        self.begin()

        def press(_):
            try:
                return self.app.leave("remove_article", self.one, pages=1).status_code
            finally:
                database.close()

        with ThreadPoolExecutor(5) as pool:
            self.assertEqual(set(pool.map(press, range(5))), {202})
        self.assertEqual(WebsiteJob.objects.count(), 1)
