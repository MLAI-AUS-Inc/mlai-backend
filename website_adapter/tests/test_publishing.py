"""One press puts an article on a founder's website, and every screen says how far it is."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import hashlib
import hmac
import json
from unittest.mock import patch

from django.db import connection as database
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from founder_tools.models import VibeRaisingCompany

from .. import publishing, queue, shown, tell
from ..models import WebsiteChange, WebsiteJob
from .support import KEY, App, Worker, Written, change, founder, later, website

CHECK, PUBLISH = WebsiteJob.CHECK, WebsiteJob.PUBLISH


class _Startup:
    """A founder with a ready website, two finished articles, and the app open."""

    def begin(self, **values):
        self.written, self.worker = Written(), Worker()
        patcher = patch.object(publishing, "_written", return_value=self.written)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.founder = founder()
        self.website = website(self.founder, **values)
        self.company = VibeRaisingCompany.objects.get(organization=self.website.organization)
        self.app = App(self.founder, self.company)
        self.one, self.two = self.written.write("How to pitch"), self.written.write("How to hire")

    def jobs(self, kind=PUBLISH):
        return list(WebsiteJob.objects.filter(kind=kind).order_by("created_at"))

    def record(self, *changes):
        """The list of changes, as an earlier job left it."""
        job = queue.ask(self.website, WebsiteJob.CONNECT)
        Worker("earlier").finish(Worker("earlier").claim("connect"), "done", changes=list(changes))
        job.delete()

    def article_change(self, article, **values):
        address = f"/blog/{article.title.lower().replace(' ', '-')}"
        return change(article_id=str(article.pk), article_version=article.version, **{"made": {"addresses": [address], "files": change()["made"]["files"]}, **values})

    def live(self, article, **values):
        """What a worker says when an article went in and a visitor finds it."""
        there = self.article_change(article, state="live", **values)
        return {**there, "landed": {"commit": "c1", "at": "2026-12-23T05:00:00+00:00", "address": f"https://example.test{there['made']['addresses'][0]}",
                                    "seen_live_at": "2026-12-23T05:02:00+00:00"}}

    def turn(self, state, **answer):
        """The next turn of whatever work is due."""
        job = self.worker.claim()
        self.assertEqual(self.worker.finish(job, state, **answer).status_code, 200)
        return job


@override_settings(ROO_API_KEY=KEY)
class Press(_Startup, TestCase):
    def setUp(self):
        self.begin()

    def edit(self, article):
        article.version = f"v{int(article.version[1:]) + 1}"

    # --- from the press to the live page

    def test_the_first_article_and_the_articles_page_go_live_with_one_press(self):
        page = change("setup", made={"addresses": ["/blog"], "files": change()["made"]["files"]})
        self.record(page)
        seen = self.app.see()
        self.assertEqual((seen["website"]["state"], seen["canPublish"], seen["articlesPage"]["id"], seen["articlesPage"]["state"]), ("ready", True, page["id"], "ready"))
        article = seen["articles"][str(self.one.pk)]
        self.assertEqual((article["state"], article["label"], article["words"], article["button"]),
                         ("ready", "Not published", "This also puts your articles page on your website.", {"text": "Publish", "does": "publish", "link": "", "busy": False, "step": ""}))
        self.assertEqual((article["other"]["text"], article["other"]["does"], seen["articlesPage"]["other"]), ("See that page", "articles_page", None))

        answer = self.app.press(self.one, page=page["id"])
        self.assertEqual((answer.status_code, answer.json()["articles"][str(self.one.pk)]["button"]["text"]), (202, "Starting…"))
        self.assertEqual(self.app.see()["articlesPage"]["state"], "publishing")
        job = self.worker.claim()
        self.assertEqual((job["kind"], job["request"]["setup"], job["request"]["articles"][0]["title"], job["request"]["pressed"]["by"], job["author"]["login"]),
                         ("publish", page["id"], "How to pitch", self.founder.pk, "ada-codes"))
        for step, text, label in (("Opening your website", "Publishing…", "Publishing"), ("Adding it to your website", "Adding it…", "Publishing: adding it"),
                                  ("Waiting for your website's own tests", "Testing it…", "Publishing: testing it")):
            self.worker.beat(job, step=step)
            article = self.app.see(self.one)
            self.assertEqual((article["button"], article["label"]), ({"text": text, "does": "", "link": "", "busy": True, "step": step}, label))
        self.assertIn("You can leave this page", self.app.see(self.one)["words"])
        self.worker.finish(job, "later", again_in=15, changes=[{**page, "state": "live"}, self.article_change(self.one, state="live")])
        self.assertEqual(self.app.see(self.one)["state"], "publishing", "it is in their code, and no visitor has it yet")
        later(seconds=15)
        self.turn("done", changes=[{"id": row["id"], "landed": {"address": f"https://example.test{row['made']['addresses'][0]}", "seen_live_at": "2026-12-23T05:02:00+00:00"}}
                                   for row in job_rows(self.website)])
        article = self.app.see(self.one)
        self.assertEqual((article["state"], article["label"], article["words"], article["liveVersion"], article["other"]), ("live", "Live", "", "v1", None))
        self.assertEqual(article["button"], {"text": "View article", "does": "link", "link": "https://example.test/blog/how-to-pitch", "busy": False, "step": ""})
        self.assertEqual(self.app.see()["articlesPage"]["button"]["link"], "https://example.test/blog")
        self.assertEqual((self.app.see(self.two)["words"], self.app.see(self.two)["other"]), ("", None), "the next article brings no page")

    def test_a_button_never_opens_an_older_copy(self):
        """GitHub Pages lets a browser keep a page for ten minutes. What visitors have for the first time keeps its plain address, because
        founders copy that one and send it round."""
        now = timezone.now()

        def seen(minutes_ago, pull_request):
            return {"pull_request": pull_request, "seen_live_at": (now - timedelta(minutes=minutes_ago)).isoformat()}

        def goes_live(article, *when, **values):
            there = self.live(article, **values)
            self.record({**there, "landed": {**there["landed"], **seen(*when)}})
            return there["id"]

        def leads():
            shows = self.app.see()
            there = [shows["articles"][str(article.pk)]["button"] for article in (self.one, self.two)]
            return [each["link"].removeprefix("https://example.test") for each in (*there, shows["articlesPage"]["button"])]

        def marked(address, minutes_ago):
            return f"{address}?updated={now - timedelta(minutes=minutes_ago):%H%M%S}"

        self.record(change("setup", state="live", made={"addresses": ["/blog"], "files": change()["made"]["files"]}, landed=seen(41, 1)))
        goes_live(self.one, 40, 1)
        self.assertEqual(leads(), ["/blog/how-to-pitch", "", "/blog"])
        two = goes_live(self.two, 30, 2)
        self.assertEqual(leads(), ["/blog/how-to-pitch", "/blog/how-to-hire", marked("/blog", 30)], "their list has another article now")
        self.edit(self.one)
        goes_live(self.one, 20, 3, kind="article_edit")
        self.assertEqual(leads(), [marked("/blog/how-to-pitch", 20), "/blog/how-to-hire", marked("/blog", 20)])
        self.record(change("removal", article_id=str(self.two.pk), state="live", takes_out=[two], landed=seen(10, 4)))
        self.assertEqual(leads(), [marked("/blog/how-to-pitch", 20), "", marked("/blog", 10)])
        goes_live(self.two, 5, 5)
        self.assertEqual(leads()[1:], [marked("/blog/how-to-hire", 5), marked("/blog", 5)], "it was there before, and then it was gone")
        with patch.object(shown, "_KEPT", timedelta(minutes=15)):
            self.assertEqual(leads(), ["/blog/how-to-pitch", marked("/blog/how-to-hire", 5), marked("/blog", 5)], "no browser has the older one any more")
        with patch.object(shown, "_KEPT", timedelta(minutes=4)):
            self.assertEqual(leads(), ["/blog/how-to-pitch", "/blog/how-to-hire", "/blog"])

    def test_a_page_that_they_always_had_may_be_in_their_browser_before_our_first_article(self):
        now, own = timezone.now(), WebsiteChange(kind="setup", state="live", made={"addresses": ["/news"], "files": []}, landed={"commit": "c0"})
        ours, older = (WebsiteChange(kind="article", article_id="a", imported=imported, made=change()["made"], landed=landed) for imported, landed in (
            (False, {"pull_request": 9, "seen_live_at": now.isoformat()}), (True, {"pull_request": 2})))
        mark = f"updated={now:%H%M%S}"
        for address, row, rows, expected in (
                ("https://example.test/news", own, [own, ours], f"https://example.test/news?{mark}"),
                ("https://example.test/news/a", ours, [own, ours], "https://example.test/news/a"),
                ("https://example.test/news/a", ours, [own, older, ours], f"https://example.test/news/a?{mark}"),
                ("https://example.test/?news=a", ours, [older, ours], f"https://example.test/?news=a&{mark}"),
                ("https://example.test/#/news/a", ours, [older, ours], f"https://example.test/?{mark}#/news/a"),
                ("", ours, [older, ours], "")):
            with self.subTest(address, rows=len(rows)):
                self.assertEqual(shown.to_open(address, row, rows), expected)

    def test_pressing_twice_publishes_once(self):
        for _ in range(3):
            self.assertEqual(self.app.press(self.one).status_code, 202)
        self.turn("done", changes=[self.live(self.one)])
        self.assertEqual(self.app.press(self.one).json()["articles"][str(self.one.pk)]["state"], "live")
        self.assertEqual(len(self.jobs()), 1)

    def test_only_what_the_founder_saw_is_published(self):
        self.record(page := change("setup"))
        seen = App(self.founder, self.company)
        for wrong, said in ((lambda: self.app.press(self.one, page=""), "Your articles page changed"), (lambda: self.app.press(self.one, page=str(self.one.pk)), "Your articles page changed"),
                            (lambda: self.edited_meanwhile(seen, page["id"]), "This article changed since you looked")):
            answer = wrong()
            self.assertEqual(answer.status_code, 409)
            self.assertIn(said, answer.json()["detail"])
            self.assertEqual(answer.json()["articles"][str(self.one.pk)]["state"], "ready", "the answer has what they need to press again")
        self.assertEqual(self.jobs(), [])

    def test_an_article_gets_the_day_on_its_founders_screen(self):
        def day(zone="", **said):
            OrganizationContentConfig.objects.filter(organization=self.website.organization).update(default_timezone=zone)
            WebsiteJob.objects.all().delete()
            with patch.object(publishing.timezone, "now", return_value=datetime.fromisoformat("2026-12-23T21:30:00+00:00")):
                self.assertEqual(self.app.press(self.one, **said).status_code, 202)
            return self.jobs()[0].request["articles"][0]["date"]

        # It is half past eight in the morning of the 24th in Melbourne, and the afternoon of the 23rd in New York.
        self.assertEqual((day(day="2026-12-24"), day(day="2026-12-23"), day("America/New_York", day="2026-12-24")), ("2026-12-24", "2026-12-23", "2026-12-24"))
        for nonsense in ("2026-12-25", "2026-12-22", "today", "", None, 20261224, ["2026-12-24"]):
            with self.subTest(nonsense):
                self.assertEqual(day(day=nonsense), "2026-12-24")
        # An older app doesn't say. Then it is the day where the startup is.
        self.assertEqual((day(), day("America/New_York"), day("Nowhere/At all"), day("Australia")), ("2026-12-24", "2026-12-23", "2026-12-24", "2026-12-24"))

    def test_an_articles_page_that_had_to_change_is_looked_at_once_more(self):
        """The founder's own website changed, and the page they saw did not fit it any more."""
        for articles in ((self.one,), ()):
            WebsiteJob.objects.all().delete()
            WebsiteChange.objects.all().delete()
            self.record(page := change("setup"))
            self.app.press(*articles, page=page["id"])
            self.turn("cancelled", result={"look_again": True}, changes=[{"id": page["id"], "state": "dropped"}, new := change("setup")])
            seen = self.app.see()
            article = seen["articles"][str(self.one.pk)]
            self.assertEqual((seen["articlesPage"]["id"], seen["articlesPage"]["words"], seen["articlesPage"]["state"]), (new["id"], shown.ENDED["look_again"], "ready"))
            self.assertEqual((article["words"], article["other"]["does"]), (shown.ENDED["look_again"] if articles else "This also puts your articles page on your website.", "articles_page"))
            self.edit(self.one)
            self.assertEqual(self.app.see(self.one)["words"], article["words"], "an edit doesn't make it untrue")
            self.assertEqual(self.app.press(*articles, page=page["id"]).status_code, 409, "that is the page from before")
            self.app.press(*articles, page=new["id"])
            self.turn("done", changes=[{"id": new["id"], "state": "live", "landed": {"seen_live_at": "2026-12-23T05:02:00+00:00"}}, *map(self.live, articles)])
            self.assertEqual({each["words"] for each in (self.app.see()["articlesPage"], *self.app.see()["articles"].values())}, {""})

    def test_an_articles_page_that_was_mended_on_its_way_is_not_offered_once_more(self):
        """It looks as before, so it goes live with this very press, under a name that the press didn't know."""
        for articles in ((self.one,), ()):
            WebsiteJob.objects.all().delete()
            WebsiteChange.objects.all().delete()
            self.record(page := change("setup"))
            self.app.press(*articles, page=page["id"])
            job, new = self.worker.claim(), change("setup")
            self.worker.beat(job, step="Looking at every page", changes=[{"id": page["id"], "state": "dropped"}, new])
            seen = self.app.see()["articlesPage"]
            self.assertEqual((seen["id"], seen["state"], seen["button"]["text"], seen["button"]["busy"]), (new["id"], "publishing", "Checking…", True))
            went_in = [{"id": new["id"], "state": "live"}, *(self.article_change(each, state="live") for each in articles)]
            self.worker.finish(job, "later", again_in=15, changes=went_in)
            self.assertEqual(self.app.see()["articlesPage"]["state"], "publishing", "it is in their code, and no visitor has it yet")
            later(seconds=15)
            self.turn("done", changes=[{"id": each["id"], "landed": {"seen_live_at": "2026-12-23T05:02:00+00:00"}} for each in went_in])
            self.assertEqual(self.app.see()["articlesPage"]["state"], "live")

    def test_a_website_with_articles_of_its_own_has_its_page_from_the_start(self):
        """What we add to its code goes in with the first article, and is no page that anybody could publish or miss."""
        self.record(page := change("setup"))
        WebsiteJob.objects.create(connection=self.website, kind="connect", state="done", result={"had_articles": True})
        theirs = {"id": page["id"], "state": "live", "label": "Live", "words": "", "other": None,
                  "button": {"text": "View your articles page", "does": "link", "link": "https://example.test/blog/one", "busy": False, "step": ""}}
        seen = self.app.see(self.one)
        self.assertEqual((seen["state"], seen["words"], self.app.see()["articlesPage"]), ("ready", "", theirs))
        self.assertEqual(self.app.press(self.one).status_code, 409, "whoever hasn't seen this change can't publish it")
        self.assertEqual(self.app.press(self.one, page=page["id"]).status_code, 202)
        self.assertIn(f"setup:{page['id']}", self.jobs()[0].about)
        self.assertEqual(self.app.see()["articlesPage"], theirs, "nothing about it is on its way")

    def test_what_they_take_out_of_their_code_before_it_shows_can_be_published_again(self):
        """At Lovable they went back to an earlier version, while we waited for them to press Publish there."""
        self.record(page := change("setup"))
        self.app.press(self.one, page=page["id"])
        there, again = self.article_change(self.one, state="live"), change("setup")
        self.turn("needs_founder", problem="press_publish_at_host", again_in=300, changes=[{**page, "state": "live"}, there])
        self.assertEqual(self.app.see(self.one)["state"], "needs_you")
        later(minutes=5)
        self.turn("cancelled", result={"taken_out": "https://github.com/ada/site/pull/1"},
                  changes=[*({"id": row["id"], "state": "taken_back"} for row in (page, there)), again])
        article = self.app.see(self.one)
        self.assertEqual((article["state"], article["label"], article["words"], article["button"]["does"]), ("ready", "Not published", shown.ENDED["taken_out"], "publish"))
        self.assertEqual(self.app.press(self.one, page=again["id"]).status_code, 202)
        self.turn("done", changes=[{"id": again["id"], "state": "live"}, self.live(self.one)])
        self.assertEqual(self.app.see(self.one)["state"], "live")

        self.edit(self.one)                                 # And the same with a change of it, which leaves the version before there.
        self.app.press(self.one)
        newer = self.article_change(self.one, kind="article_edit", state="live")
        self.turn("needs_founder", problem="press_publish_at_host", again_in=300, changes=[newer])
        later(minutes=5)
        self.turn("cancelled", result={"taken_out": "https://github.com/ada/site/pull/2"}, changes=[{"id": newer["id"], "state": "taken_back"}])
        article = self.app.see(self.one)
        self.assertEqual((article["state"], article["words"], article["button"]["text"], article["liveVersion"]), ("changed", shown.ENDED["taken_out"], "Publish changes", "v1"))

    def test_what_they_take_out_of_their_code_after_it_was_live_can_be_published_again(self):
        """They went back to an earlier version of their website, and forward again. A worker sees in their code what is there."""
        def look(*changes):
            queue.ask(self.website, CHECK, about=[queue.LOOK, "f" * 40], request={"look": True})
            self.turn("done", changes=[{"id": change["id"], "state": state} if change["id"] in known else {**change, "state": state} for change, state in changes])

        def shows(article, *expected):
            now = self.app.see(article)
            self.assertEqual((now["label"], now["words"], now["button"]["text"]), expected)

        three, words = self.written.write("How to sell"), shown.ENDED["taken_out"]
        page, one, two, again = change("setup", state="live"), self.live(self.one), self.live(self.two), change("setup")
        known = {each["id"] for each in (page, one, two)}
        self.record(page, one, two)
        look((page, "taken_back"), (one, "taken_back"), (two, "taken_back"), (again, "waiting"))
        listed = self.app.see()["articlesPage"]
        self.assertEqual((listed["id"], listed["label"], listed["words"], listed["button"]["does"]), (again["id"], "Not published", words, "publish"))
        shows(self.one, "Not published", words, "Publish")
        shows(three, "Not published", "This also puts your articles page on your website.", "Publish")
        self.assertFalse(publishing.holds(self.website.organization, str(self.one.pk)))

        self.app.press(self.one, page=again["id"])
        self.turn("cancelled", result={"look_again": True})
        shows(self.one, "Not published", shown.ENDED["look_again"], "Publish")
        self.app.press(self.one, page=again["id"])
        self.turn("done", changes=[{"id": again["id"], "state": "live"}, once_more := self.live(self.one)])
        shows(self.one, "Live", "", "View article")
        shows(self.two, "Not published", words, "Publish")
        look((two, "live"))
        shows(self.two, "Live", "", "View article")

        self.edit(self.one)
        self.app.press(self.one)
        self.turn("done", changes=[edit := self.live(self.one, kind="article_edit")])
        known |= {edit["id"]}
        look((edit, "taken_back"))
        shows(self.one, "Live, without your last changes", words, "Publish changes")
        look((edit, "live"))
        shows(self.one, "Live", "", "View article")
        self.record(change("removal", state="live", takes_out=[edit["id"], once_more["id"], two["id"]]))
        for article in (self.one, self.two):
            shows(article, "Not published", "", "Publish")          # They took these off in the app.

    def test_what_we_took_back_ourselves_has_a_reason_of_its_own(self):
        """Their host could not build it. An edit may mend that, and nobody took anything out of their code."""
        self.record(page := change("setup"))
        self.app.press(self.one, page=page["id"])
        self.turn("needs_founder", problem="site_does_not_build", changes=[
            {**page, "state": "taken_back"}, self.article_change(self.one, state="taken_back"), change("setup")])
        self.assertIn("doesn't build", self.app.see(self.one)["words"])
        self.edit(self.one)
        now = self.app.see()
        self.assertEqual((now["articles"][str(self.one.pk)]["words"], now["articlesPage"]["words"]), ("This also puts your articles page on your website.", ""))

    def edited_meanwhile(self, app, page):
        body = {"company_id": str(self.company.pk), "articlesPage": page, "articles": [{"id": str(self.one.pk), "version": "v0"}]}
        return app.http.post("/api/v1/my-startup/publishing/", body, format="json")

    def test_the_articles_page_can_go_first_and_a_blog_they_had_needs_none(self):
        self.record(page := change("setup"))
        alone = self.app.http.get("/api/v1/my-startup/publishing/", {"company_id": str(self.company.pk), "article": ""}).json()
        self.assertEqual((alone["articlesPage"]["id"], alone["articles"]), (page["id"], {}), "a screen can ask for this page alone")
        self.assertEqual(self.app.press(page=page["id"]).status_code, 202)
        self.assertEqual((self.jobs()[0].about, self.jobs()[0].request["articles"]), ([f"setup:{page['id']}"], []))
        self.app.press(self.one, page=page["id"])
        self.assertEqual(self.turn("done", changes=[{"id": page["id"], "state": "live"}])["request"]["setup"], page["id"], "nobody had begun, so both go together")
        self.assertEqual(self.app.see(self.one)["words"], "")

        self.record(change("setup", made={"files": []}))
        self.website.website_setup.facts = {"host": "vercel", "articles_at": "/news"}
        self.website.website_setup.save()
        self.assertEqual((self.app.see()["articlesPage"]["state"], self.app.see()["articlesPage"]["button"]["link"]), ("live", "https://example.test/news"))
        self.assertEqual(self.app.press(self.two).status_code, 202, "there is no page they would have to look at")

    # --- an edit after the press

    def test_an_edit_before_anybody_began_replaces_the_press(self):
        self.app.press(self.one)
        self.edit(self.one)
        self.assertEqual((self.app.see(self.one)["state"], self.app.see(self.one)["button"]["text"]), ("ready", "Publish"))
        self.app.press(self.one)
        self.assertEqual([(job.state, job.about) for job in self.jobs()], [("cancelled", [f"{self.one.pk}:v1"]), ("queued", [f"{self.one.pk}:v2"])])

    def test_an_edit_while_it_is_worked_on_stops_it_when_it_is_not_in_yet_and_loses_no_other_article(self):
        self.app.press(self.one, self.two)
        job = self.worker.claim()
        self.worker.beat(job, step="Checking it with your newest code")
        self.edit(self.one)
        self.assertEqual(self.app.press(self.one).json()["articles"][str(self.one.pk)]["button"]["text"], "Waiting…")
        self.assertFalse(self.worker.beat(job).json()["go_on"])
        self.worker.finish(job, "cancelled")
        again = self.worker.claim()
        self.assertEqual(sorted((each["title"], each["version"]) for each in again["request"]["articles"]), [("How to hire", "v1"), ("How to pitch", "v2")])

    def test_an_edit_of_what_is_going_live_waits_for_it(self):
        self.app.press(self.one)
        self.turn("later", again_in=15, changes=[self.article_change(self.one, state="live")])
        self.edit(self.one)
        now = self.app.see(self.one)
        self.assertEqual((now["state"], now["label"], now["button"]["text"], now["other"]), ("changed", "Not live yet", "Publish changes", None))
        self.assertIn("is going live now", now["words"])
        self.app.press(self.one)
        self.assertEqual((self.app.see(self.one)["button"]["text"], [job.state for job in self.jobs()]), ("Waiting…", ["queued", "queued"]))
        self.assertIsNone(self.worker.claim())
        later(seconds=15)
        self.assertEqual(self.turn("done")["request"]["articles"][0]["version"], "v1")
        self.assertEqual(self.turn("done", changes=[self.live(self.one, kind="article_edit")])["request"]["articles"][0]["version"], "v2")
        self.assertEqual(self.app.see(self.one)["state"], "live")

    def test_an_edit_replaces_what_waits_for_a_person_whether_it_is_in_or_not(self):
        for merged in (False, True):
            WebsiteJob.objects.all().delete()
            self.app.press(self.one)
            self.turn("needs_founder", problem="press_publish_at_host" if merged else "needs_review_on_github", again_in=300,
                      changes=[self.article_change(self.one, state="live" if merged else "waiting")])
            self.edit(self.one)
            self.assertEqual(self.app.see(self.one)["state"], "changed" if merged else "ready")
            self.app.press(self.one)
            self.assertEqual([job.state for job in self.jobs()], ["cancelled", "queued"])

    def test_a_live_article_that_was_edited(self):
        self.record(self.live(self.one))
        self.edit(self.one)
        now = self.app.see(self.one)
        self.assertEqual((now["state"], now["version"], now["liveVersion"], now["label"], now["button"]["text"], now["other"]["link"]),
                         ("changed", "v2", "v1", "Live, without your last changes", "Publish changes", "https://example.test/blog/how-to-pitch"))
        self.assertEqual(now["words"], "Your website still shows it without your last changes.")

    def test_an_edit_of_what_no_visitor_has_found_yet(self):
        """At a host where the founder publishes, the version before the edit is in their code and nowhere else."""
        def shows(*expected):
            now = self.app.see(self.one)
            self.assertEqual((now["state"], now["liveVersion"], now["label"], now["words"], now["button"]["text"], now["other"] and now["other"]["text"]), expected)

        def hears():
            return publishing.progress(self.website.organization, self.one)

        def by_hand(at, **values):
            self.turn("needs_founder", problem="publish_it_yourself", again_in=60, changes=[
                self.article_change(self.one, state="live", landed={"commit": "c1", "at": f"2026-12-23T{at}:00+00:00", "by_hand": True}, **values)])

        waiting, live = "It is in your website's code without your last changes, and visitors don't see it yet.", "Your website still shows it without your last changes."
        self.app.press(self.one)
        by_hand("04:00")
        told = hears()
        self.assertEqual((told["state"], told["words"]), ("needs_you", self.app.see(self.one)["words"]))
        self.edit(self.one)
        shows("changed", "v1", "Not live yet", waiting, "Publish changes", None)
        self.assertEqual(hears(), told, "nobody hears that it is live")
        self.one.not_ready = "Give it a headline first."
        shows("not_ready", "v1", "Not live yet", self.one.not_ready, "Publish", None)
        self.one.not_ready = ""

        WebsiteJob.objects.all().delete()               # Whoever keeps us out is not asked for ever.
        shows("changed", "v1", "Live, without your last changes",
              "It is in your website's code without your last changes. We couldn't check it on your website.", "Publish changes", "View article")
        self.app.press(self.one)
        self.turn("done", changes=[self.live(self.one, kind="article_edit")])
        self.edit(self.one)
        self.app.press(self.one)
        by_hand("06:00", kind="article_edit")
        self.edit(self.one)
        shows("changed", "v3", "Live, without your last changes", live, "Publish changes", "View article")
        self.assertEqual((hears()["state"], hears()["words"]), ("changed", live), "visitors have the one before that")

    def test_a_new_version_comes_with_the_one_that_is_live(self):
        self.app.press(self.one)
        self.assertNotIn("live", self.turn("done", changes=[self.live(self.one)])["request"])
        self.edit(self.one)
        self.app.press(self.one, self.two)
        live = self.worker.claim()["request"]["live"]
        self.assertEqual({name: (package["title"], package["version"]) for name, package in live.items()}, {str(self.one.pk): ("How to pitch", "v1")})
        WebsiteJob.objects.all().delete()
        self.app.press(self.one)
        self.assertNotIn("live", self.worker.claim()["request"], "one that went there before we kept them")

    # --- several articles, and checks

    def test_presses_nobody_began_with_go_together(self):
        for article in (self.one, self.two):
            self.app.press(article)
        self.assertEqual([job.state for job in self.jobs()], ["cancelled", "queued"])
        self.assertEqual({each["title"] for each in self.turn("done")["request"]["articles"]}, {"How to pitch", "How to hire"})

    def test_a_second_press_waits_behind_the_first(self):
        self.app.press(self.one)
        self.worker.beat(first := self.worker.claim(), step="Going live")
        self.app.press(self.two)
        behind = self.app.see(self.two)
        self.assertEqual((behind["state"], behind["button"]["text"], behind["words"]),
                         ("publishing", "Waiting…", "Something else on your website is being finished first. This one follows by itself."))
        self.assertEqual(self.app.see(self.one)["button"]["text"], "Going live…")
        self.worker.finish(first, "done", changes=[self.live(self.one)])
        self.assertEqual(self.app.see(self.two)["button"]["text"], "Starting…")
        queue.ask(self.website, CHECK, about=["another:v1"])
        WebsiteJob.objects.filter(kind=CHECK).update(created_at=first_press(self.jobs()) - queue.timedelta(hours=1))
        self.assertEqual(self.app.see(self.two)["button"]["text"], "Starting…", "a check nobody began with comes after a press")

    def test_a_press_waits_for_the_check_of_this_very_version_and_for_no_other(self):
        def check(article, version):
            return queue.ask(self.website, CHECK, about=[queue.of_article(article.pk, version)])

        waiting = check(self.one, "v1")
        self.app.press(self.one)
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "cancelled", "a publish checks for itself")
        for about, version, ends in ((self.one, "v1", None), (self.one, "v0", "cancel"), (self.two, "v1", "make_way")):
            WebsiteJob.objects.all().delete()
            check(about, version)
            self.worker.beat(self.worker.claim(), step="Building a copy of your website")
            self.app.press(self.one)
            self.assertEqual(self.jobs(CHECK)[0].stop, ends or "")
            self.assertEqual(self.app.see(self.one)["button"]["text"], "Waiting…" if ends else "Checking…")

    def test_an_article_that_could_not_go_with_the_others_gets_a_turn_of_its_own(self):
        self.app.press(self.one, self.two)
        left_out = {"left_out": [{"article_id": str(self.two.pk), "why": "Its table is too wide"}]}
        self.turn("done", changes=[self.live(self.one)], result=left_out)
        self.assertEqual((self.app.see(self.one)["state"], self.app.see(self.two)["state"]), ("live", "publishing"), "what works goes live now")
        alone = self.turn("done", result=left_out)
        self.assertEqual([each["title"] for each in alone["request"]["articles"]], ["How to hire"])
        self.assertEqual((self.app.see(self.two)["state"], self.app.see(self.two)["button"]), ("on_us", None), "it was alone, so a person has to look")
        ours = self.jobs()[2]
        self.assertEqual((ours.state, ours.problem, ours.problem_words), ("needs_us", "needs_a_person", "Its table is too wide"))
        queue.again(ours)
        self.turn("done", changes=[self.live(self.two)])
        self.assertEqual((self.app.see(self.two)["state"], len(self.jobs())), ("live", 3))

    def test_a_screen_asks_again_soon_only_while_something_happens(self):
        self.assertEqual(self.app.see()["pollAfterMs"], 60_000)
        self.assertEqual(self.app.press(self.one).json()["pollAfterMs"], 3_000)
        self.assertEqual(self.app.see()["pollAfterMs"], 3_000)
        self.turn("needs_founder", problem="host_refused")
        self.assertEqual(self.app.see()["pollAfterMs"], 20_000)

    # --- when it can't go on

    def test_the_founder_reads_one_reason_and_what_to_press(self):
        link = "https://github.com/ada/site/pull/7"
        for problem, state, button, other in (
                ("needs_review_on_github", "needs_founder", "Open on GitHub", None), ("host_refused", "needs_founder", "Open Vercel", "Try again"),
                ("host_is_full", "needs_founder", "Open Vercel", "Try again"), ("publish_it_yourself", "needs_founder", "Open Vercel", None),
                ("needs_setting", "needs_founder", "Try again", None), ("reconnect_github", "needs_founder", "Connect GitHub", None),
                ("our_machine", "needs_us", "Try again", None), ("host_could_not_build", "needs_us", None, None), ("needs_a_person", "needs_us", None, None)):
            WebsiteJob.objects.all().delete()
            self.app.press(self.one)
            self.turn(state, problem=problem, link=link)
            now = self.app.see(self.one)
            theirs = state == "needs_founder" and problem != "host_is_full"         # They may do something about that, and needn't.
            self.assertEqual((now["state"], now["button"] and now["button"]["text"], now["other"] and now["other"]["text"]),
                             ("needs_you" if theirs else "on_us", button, other), problem)
            self.assertTrue(now["words"].endswith("."), problem)

    def test_it_looks_again_when_the_founder_comes_back_or_github_says_something(self):
        for something in (lambda: self.app.see(), lambda: self.github("pull_request_review", {"action": "submitted", "repository": {"id": 42, "full_name": "ada/site"}}),
                          lambda: self.github("installation", {"action": "created", "installation": {"id": 123}})):
            WebsiteJob.objects.all().delete()
            self.app.press(self.one)
            for pause in ({"again_in": 3600}, {}):
                self.turn("needs_founder", problem="reconnect_github", **pause)
                something()
                self.assertIsNone(self.worker.claim(), "it has only just looked")
                WebsiteJob.objects.update(updated_at=self.jobs()[0].updated_at - queue.timedelta(seconds=30))
                self.github("push", {"repository": {"id": 43}, "installation": {"id": 123}})
                self.assertIsNone(self.worker.claim(), "that was somebody else's repository")
                something()
        self.turn("needs_founder", problem="needs_setting", again_in=3600)
        WebsiteJob.objects.update(updated_at=self.jobs()[0].updated_at - queue.timedelta(seconds=30))
        self.app.see()
        self.assertIsNone(self.worker.claim(), "this one takes a whole build each time")
        for odd in ([], {}, {"repository": "not an object", "installation": None}):
            self.assertEqual(queue.heard_from_github(odd), 0)

    def github(self, event, body):
        """What GitHub sends, signed."""
        raw = json.dumps(body).encode()
        with self.settings(GITHUB_WEBHOOK_SECRET="a-secret-for-tests"):
            answer = self.client.post("/api/content-factory/github/webhook", raw, content_type="application/json", HTTP_X_GITHUB_EVENT=event,
                                      HTTP_X_HUB_SIGNATURE_256="sha256=" + hmac.new(b"a-secret-for-tests", raw, hashlib.sha256).hexdigest())
        self.assertEqual(answer.status_code, 200, answer.content)

    def test_trying_again_counts_even_while_it_is_just_looking(self):
        self.app.press(self.one)
        self.turn("needs_founder", problem="host_refused", again_in=3600)
        first = self.jobs()[0].request["pressed"]
        self.app.press(self.one)
        self.assertEqual((self.jobs()[0].state, self.app.see(self.one)["state"]), ("queued", "publishing"))
        self.assertNotEqual(self.jobs()[0].request["pressed"], first)
        self.turn("needs_founder", problem="host_refused", again_in=0)
        for ending, dies in ((("needs_founder", {"problem": "host_refused", "again_in": 3600}), False), (("cancelled", {}), False), (None, True)):
            looking, before = self.worker.claim(), self.jobs()[0].request["pressed"]
            self.app.press(self.one)
            self.assertEqual(self.app.see(self.one)["state"], "publishing")
            self.assertFalse(self.worker.beat(looking).json()["go_on"])
            later(minutes=4) if dies else self.worker.finish(looking, ending[0], **ending[1])
            job = self.worker.claim()
            self.assertNotEqual(job["request"]["pressed"], before)
            self.worker.finish(job, "needs_founder", problem="host_refused", again_in=0)

    def test_the_startups_home_hears_how_far_it_is(self):
        def progress():
            now = publishing.progress(self.website.organization, self.one)
            return now and (now["state"], now["link"])

        self.assertIsNone(progress())
        self.app.press(self.one)
        self.assertEqual(progress(), ("publishing", ""))
        self.turn("needs_founder", problem="host_refused")
        self.assertEqual(progress(), ("needs_you", ""))
        self.assertEqual(publishing.progress(self.website.organization, self.one)["words"], self.app.see(self.one)["words"])
        self.edit(self.one)
        self.assertIsNone(progress(), "a new version is a draft until it is published")
        self.app.press(self.one)
        self.turn("done", changes=[self.live(self.one)])
        self.assertEqual(progress(), ("live", "https://example.test/blog/how-to-pitch"))
        self.edit(self.one)
        self.assertEqual(progress(), ("changed", "https://example.test/blog/how-to-pitch"))
        self.app.press(self.one)
        self.turn("needs_us", problem="needs_a_person")
        self.assertEqual(progress(), ("on_us", "https://example.test/blog/how-to-pitch"))
        queue.ask(self.website, WebsiteJob.REMOVE, about=[f"article:{self.one.pk}"])
        self.assertIsNone(progress())
        WebsiteJob.objects.all().delete()
        self.app.press(self.two)
        self.turn("cancelled", result={"closed_on_github": "https://github.com/ada/site/pull/2"})
        self.assertEqual(publishing.progress(self.website.organization, self.two), {"state": "not_there", "words": shown.ENDED["closed_on_github"], "link": ""})
        self.app.press(self.two)
        self.assertEqual(publishing.progress(self.website.organization, self.two)["state"], "publishing")
        WebsiteJob.objects.all().delete()
        with patch.object(publishing, "standing", return_value=({"state": "needs_you", "words": "Nothing answers.", "action": None}, None)):
            self.assertIsNone(publishing.progress(self.website.organization, self.two), "nobody asked for this one")

    def test_our_own_trouble_shows_after_a_while(self):
        self.app.press(self.one)
        for longer in (False, True):
            self.turn("again", words="GitHub: 502")
            self.assertEqual((self.app.see(self.one)["state"], "longer than usual" in self.app.see(self.one)["words"]), ("publishing", longer))
            later(hours=1)

    def test_a_website_that_is_not_ready(self):
        for standing, words, button in (("not_connected", "Connect your website", ("Connect your website", "connect")), ("getting_ready", "We are getting your website ready", ("Publish", "")),
                                        ("leaving", "Your website is being disconnected.", ("Publish", "")), ("cannot", "Your articles live in another system", ("Publish", "")),
                                        ("needs_you", "Nothing answers", ("Check the address", "address"))):
            action = {"does": "address", "text": "Check the address", "link": ""} if standing == "needs_you" else None
            said = {"needs_you": "Nothing answers at your website's address.", "cannot": "Your articles live in another system."}.get(standing, "Reading your code")
            with patch.object(publishing, "standing", return_value=({"state": standing, "words": said, "action": action}, None)):
                now, answer = self.app.see(self.one), self.app.press(self.one)
            self.assertEqual((now["state"], now["button"]["text"], now["button"]["does"]), (standing, *button))
            self.assertIn(words, now["words"])
            self.assertEqual((answer.status_code, answer.json()["detail"]), (409, now["words"]))
        self.assertEqual(self.jobs(), [])

    def test_an_article_that_is_not_finished(self):
        self.one.not_ready = "A new picture is still being made."
        self.assertEqual((self.app.see(self.one)["state"], self.app.see(self.one)["button"]["does"]), ("not_ready", ""))
        self.assertEqual(self.app.press(self.one).json()["detail"], self.one.not_ready)
        self.assertEqual(self.app.press(self.written.write("Another"), self.one).status_code, 409)
        self.assertEqual(self.jobs(), [], "all of a press, or nothing")

    def test_a_removal_shows_too(self):
        self.record(self.live(self.one))
        queue.ask(self.website, WebsiteJob.REMOVE, about=[f"article:{self.one.pk}"])
        self.assertEqual((self.app.see(self.one)["state"], self.app.see(self.one)["button"]["text"], self.app.see(self.two)["state"]), ("removing", "Starting…", "ready"))
        gone = change("removal", state="live", takes_out=[str(WebsiteChange.objects.get().pk)])
        self.turn("done", changes=[gone])
        self.assertEqual((self.app.see(self.one)["state"], self.app.press(self.one).status_code), ("ready", 202), "it can be published again")

    def test_what_is_on_the_website_or_on_its_way_there_can_not_just_be_deleted(self):
        def held():
            return publishing.holds(self.website.organization, str(self.one.pk)), publishing.holds(self.website.organization, str(self.two.pk))

        queue.ask(self.website, CHECK, about=[queue.of_article(self.one.pk, "v1")])
        self.assertEqual(held(), (False, False), "a check puts nothing online")
        self.app.press(self.one)
        self.assertEqual(held(), (True, False))
        self.turn("done", changes=[self.live(self.one)])
        self.edit(self.one)
        self.assertEqual(held(), (True, False), "in whatever version")
        queue.ask(self.website, WebsiteJob.REMOVE, about=[f"article:{self.one.pk}"])
        self.assertEqual(held(), (True, False))
        self.turn("done", changes=[change("removal", state="live", takes_out=[str(WebsiteChange.objects.get().pk)])])
        self.assertEqual(held(), (False, False))
        OrganizationContentConfig.objects.filter(organization=self.website.organization).update(website_connection=None)
        self.assertEqual(held(), (False, False))

    # --- who may

    def test_only_those_who_may_publish_can(self):
        with patch.object(publishing, "may_publish", return_value=False):
            now, answer = self.app.see(), self.app.press(self.one)
        self.assertEqual((now["canPublish"], now["articles"][str(self.one.pk)]["button"]["does"], now["articles"][str(self.one.pk)]["words"]), (False, "", shown.NOT_YOURS))
        self.assertEqual((answer.status_code, self.jobs()), (403, []))
        stranger = founder()
        website(stranger)
        app = App(stranger, VibeRaisingCompany.objects.get(profile__user=stranger))
        self.assertEqual(app.press(self.one, company=self.company).status_code, 404)

    def test_what_makes_no_sense_is_refused(self):
        for wrong in ({}, {"articles": "all"}, {"articles": [{"id": "x", "version": "v1"}]}, {"articles": [{"id": str(self.one.pk)}]}, {"articlesPage": 7},
                      {"articles": [{"id": str(self.one.pk), "version": "v1"}] * 51}):
            answer = self.app.http.post("/api/v1/my-startup/publishing", {"company_id": str(self.company.pk), **wrong}, format="json")
            self.assertEqual(answer.status_code, 400, wrong)
        self.assertEqual(self.app.http.post("/api/v1/my-startup/publishing", {"company_id": str(self.company.pk), "articles": [
            {"id": str(self.website.pk), "version": "v1"}]}, format="json").status_code, 404)

    def test_a_backend_without_articles_says_so_and_nothing_breaks(self):
        with patch.object(publishing, "_written", return_value=None):
            self.assertEqual(self.app.see()["articles"], {})
            self.assertEqual(self.app.press(self.one).status_code, 404)


def first_press(jobs):
    return min(job.created_at for job in jobs)


def job_rows(connection):
    return [{"id": str(row.pk), "made": row.made} for row in WebsiteChange.objects.filter(connection=connection)]


@override_settings(ROO_API_KEY=KEY, MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True, COMMUNITY_CHAT_FRONTEND_URL="https://chat.mlai.au")
class Afterwards(_Startup, TestCase):
    """What people hear who closed the app after their press."""

    def setUp(self):
        self.begin()

    def told(self):
        for _ in range(2):
            self.assertEqual(tell.sweep()["status"], "completed")
        written = OrganizationContentConfig.objects.get(organization=self.website.organization).pillar_strategy or {}
        letters = [each["subject"] for each in (written.get("founder_notices") or {}).get("outbox", {}).values() if each["channel"] == "email"]
        return [each["details"]["problem"] for each in (written.get("ops_alerts") or {}).values()], letters

    def test_a_publish_that_came_to_nothing(self):
        for how, words in shown.ENDED.items():
            WebsiteJob.objects.all().delete()
            self.app.press(self.one)
            self.turn("cancelled", result={how: True})
            self.assertEqual((self.app.see(self.one)["state"], self.app.see(self.one)["words"]), ("ready", words))
            staff, letters = self.told()
        self.assertEqual((staff, letters), ([], ["Your article isn't on your website yet"] * len(shown.ENDED)))
        self.record(page := change("setup"))
        self.app.press(page=page["id"])
        self.turn("needs_founder", problem="host_refused")
        self.assertIn("Your articles page isn't on your website yet", self.told()[1])
        WebsiteChange.objects.all().delete()
        WebsiteJob.objects.all().delete()
        self.app.press(self.one)
        self.turn("done", changes=[self.live(self.one)])
        self.assertEqual(self.app.see(self.one)["words"], "")

    def test_several_articles_of_which_one_stayed_behind(self):
        three = self.written.write("How to sell")
        self.app.press(self.one, self.two, three)
        left_out = {"left_out": [{"article_id": str(self.two.pk), "why": "Its table is too wide"}]}
        self.turn("done", changes=[self.live(self.one), self.live(three)], result=left_out)
        self.assertEqual(self.told(), ([], ["Your articles are live!"]))
        self.turn("done", result=left_out)
        staff, letters = self.told()
        self.assertEqual((staff, sorted(letters)), (["needs_a_person"], ["Your article isn't on your website yet", "Your articles are live!"]))
        written = OrganizationContentConfig.objects.get(organization=self.website.organization).pillar_strategy
        self.assertIn("2 articles are now on example.test.", [each["body"] for each in written["founder_notices"]["outbox"].values()])

    def test_a_change_to_an_article_that_visitors_have_already_is_called_a_change(self):
        three = self.written.write("How to sell")
        self.record(self.live(self.one), self.live(self.two), {**self.live(three), "state": "taken_back"})
        self.one.version = self.two.version = three.version = "v2"
        link = {"link": "https://example.test/blog/how-to-pitch"}

        def letters_after(pressed, **ending):
            WebsiteJob.objects.all().delete()
            OrganizationContentConfig.objects.filter(organization=self.website.organization).update(pillar_strategy={})
            self.app.press(*pressed)
            self.turn(**ending)
            self.told()
            kept = OrganizationContentConfig.objects.get(organization=self.website.organization).pillar_strategy["founder_notices"]["outbox"]
            return {(each["subject"], each["body"]) for each in kept.values()}

        waits = {"state": "needs_founder", "problem": "press_publish_at_host"}
        self.assertEqual({subject for subject, _ in letters_after([self.one], **waits)}, {"Your change isn't on your website yet"})
        self.assertEqual({subject for subject, _ in letters_after([self.one, self.two], **waits)}, {"Your changes aren't on your website yet"})
        self.assertEqual({subject for subject, _ in letters_after([self.one, three], **waits)}, {"Your article isn't on your website yet"})
        edits = [self.live(article, kind="article_edit") for article in (self.one, self.two)]
        self.assertEqual(letters_after([self.one, self.two], state="done", changes=edits, result=link),
                         {("Your changes are live!", "The new versions of 2 articles are now on example.test.")})
        self.one.version = "v3"
        self.assertEqual(letters_after([self.one], state="done", result=link), {("Your change is live!", "The new version of How to pitch is now on example.test.")})
        self.assertEqual(letters_after([self.one], state="done", result={**link, "opened": False}),
                         {("Your change is published", "The new version of How to pitch is in your website's code. We couldn't check it on example.test.")})
        self.assertEqual(letters_after([three], state="done", changes=[self.live(three)], result=link), {("Your article is live!", "How to sell is now on example.test.")})

    def test_the_letter_about_a_change_opens_the_new_words(self):
        def links(article, number, **values):
            WebsiteJob.objects.all().delete()
            OrganizationContentConfig.objects.filter(organization=self.website.organization).update(pillar_strategy={})
            self.app.press(article)
            there, now = self.live(article, **values), timezone.now()
            there["landed"].update(pull_request=number, seen_live_at=now.isoformat())
            address = there["landed"]["address"]
            self.turn("done", changes=[there], result={"link": address, "links": {there["id"]: address}})
            self.told()
            kept = OrganizationContentConfig.objects.get(organization=self.website.organization).pillar_strategy["founder_notices"]["outbox"]
            return {each["link"].replace(f"{now:%H%M%S}", "<now>") for each in kept.values()}

        self.assertEqual(links(self.one, 1), {"https://example.test/blog/how-to-pitch"})
        self.one.version = "v2"
        self.assertEqual(links(self.one, 2, kind="article_edit"), {"https://example.test/blog/how-to-pitch?updated=<now>"})

    def test_one_that_we_ended_ourselves_is_no_news(self):
        self.app.press(self.one)
        self.app.press(self.two)
        self.assertEqual(self.told(), ([], []))

    def test_our_staff_hears_when_nobody_takes_the_work(self):
        self.app.press(self.one)
        self.assertEqual(self.told()[0], [])
        WebsiteJob.objects.update(updated_at=self.jobs()[0].updated_at - queue.timedelta(minutes=21))
        self.assertEqual(self.told(), (["nobody_came"], []))
        self.turn("later", again_in=30)
        later(minutes=10)
        self.assertEqual(self.told()[0], ["nobody_came"])


@override_settings(ROO_API_KEY=KEY)
class ManyAtOnce(_Startup, TransactionTestCase):
    def test_a_press_on_several_devices_in_the_same_moment_is_one_job(self):
        self.begin()
        apps = [App(self.founder, self.company) for _ in range(6)]

        def press(app):
            try:
                return app.press(self.one).status_code
            finally:
                database.close()

        with ThreadPoolExecutor(len(apps)) as threads:
            self.assertEqual(list(threads.map(press, apps)), [202] * 6)
        self.assertEqual([job.state for job in self.jobs()], ["queued"])
