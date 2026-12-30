"""An article on a copy of the website, before anybody presses Publish."""
from datetime import datetime, timedelta
from functools import partial
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from content_factory.models import OrganizationContentConfig

from .. import check_for, connecting, publishing, queue, renew_look, start_check, state_of, tell
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import KEY, Worker, Written, change, founder, later, packed, unpacked, website


PAGES = [{"page": "/blog/one", "width": "phone", "address": "website-adapter/a/b/article-phone.html.gz"}]


def package(version="v1", article="article-1"):
    return {"format": "mlai-article-2", "article_id": article, "version": version, "title": f"{article} {version}"}


@override_settings(ROO_API_KEY=KEY)
class Trying(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        signed = patch("core.firebase_utils.create_signed_read_url", side_effect=lambda address, expires_in: f"https://signed.test/{address}")
        signed.start()
        self.addCleanup(signed.stop)
        self.user, self.worker = founder(), Worker()
        self.website = website(self.user)

    def start(self, *args, **more):
        return start_check(self.website, package(*args, **more), self.user)

    def tried(self, job, version="v1", **row):
        """The worker looked at it."""
        self.worker.finish(job, "done", changes=[change(article_version=version, check={
            "passed": True, "at": "2026-12-24T01:00:00+00:00", "remarks": ["The table scrolls on a phone"], "pages": PAGES,
            "pictures": [{"page": "/blog/one", "width": "phone", "address": "website-adapter/a/b/one.jpg"}]}, **row)])

    def look(self, version="v1"):
        return check_for(self.website, "article-1", version)

    def test_what_a_look_shows(self):
        job = self.start()
        self.assertEqual((job.kind, job.about, job.asked_by), ("check", ["article-1:v1"], self.user))
        self.assertEqual(self.start().pk, job.pk, "it is on its way")
        nothing = {"words": "", "step": "", "minutes": 0, "tomorrow": "", "publishing": False, "version": "", "at": "", "address": "", "pages": [], "pictures": [], "remarks": [], "in_code": False, "live": "",
                   "website": {"state": "ready", "words": "", "home": "https://example.test", "articles_at": ""}}
        self.assertEqual(self.look(), {**nothing, "state": "working"})
        claimed = self.worker.claim()
        self.worker.beat(claimed, step="Building a copy of your website")
        self.assertEqual((self.look()["state"], self.look()["step"]), ("working", "Building a copy of your website"))
        self.assertEqual((claimed["request"]["articles"], claimed["request"]["live"]), ([{**package(), "date": publishing.day_of(self.website.organization)}], {}))
        self.tried(claimed)
        shown = {**nothing, "state": "done", "version": "v1", "at": "2026-12-24T01:00:00+00:00", "address": "/blog/one", "remarks": ["The table scrolls on a phone"], "pages": PAGES,
                 "pictures": [{"page": "/blog/one", "width": "phone", "link": "https://signed.test/website-adapter/a/b/one.jpg"}]}
        self.assertEqual(self.look(), shown)
        self.assertIsNone(self.start(), "nothing is left to try")
        self.assertEqual(self.look("v2"), {**shown, "state": ""}, "what was there before is better than nothing, and says what it is")
        self.assertIsNotNone(self.start("v2"))
        self.assertEqual(self.look("v2"), {**shown, "state": "working"})
        self.worker.finish(self.worker.claim(), "needs_us", problem="our_machine")
        self.assertEqual((self.look("v2")["state"], self.look("v2")["version"]), ("waiting", "v1"))
        self.assertTrue(self.look("v2")["words"])

    def test_somebody_who_waits_behind_other_websites_knows_for_how_long(self):
        others = [website(founder(name)) for name in ("bo", "cy", "di")]
        for number, other in enumerate(others):
            start_check(other, package(article=f"article-{number + 2}"))
        renew_look(website(founder("ed")))
        self.start()
        self.assertEqual(self.look()["minutes"], 0, "somebody may come any moment")
        WebsiteJob.objects.update(updated_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.look()["minutes"], 0, "nobody works yet, so nobody can tell")
        first = self.worker.claim()
        self.assertEqual((first["request"]["articles"][0]["article_id"], self.look()["minutes"]), ("article-2", 15), "two more, and seeing whether a design is new takes seconds")
        self.worker.finish(first, "done")
        self.worker.finish(self.worker.claim(), "done")
        self.worker.claim()
        self.assertEqual((self.look()["state"], self.look()["minutes"]), ("working", 5))
        self.worker.finish(WebsiteJob.objects.filter(state="working").values("id").get(), "done")
        for _ in range(2):
            claimed = self.worker.claim()
        self.assertEqual((claimed["request"]["articles"][0]["article_id"], self.look()["minutes"]), ("article-1", 0))

    def test_a_press_on_publish_is_no_try(self):
        self.start()
        self.tried(self.worker.claim())
        queue.ask(self.website, WebsiteJob.PUBLISH, about=["article-1:v1"], request={"articles": [package()]})
        WebsiteJob.objects.update(updated_at=timezone.now() - timedelta(minutes=1))
        now = self.look()
        self.assertEqual((now["state"], now["publishing"], now["minutes"], now["version"], now["pages"]), ("working", True, 0, "v1", PAGES))

    def test_a_version_that_was_tried_before_pages_were_kept_is_tried_once_more(self):
        self.start()
        self.tried(self.worker.claim())
        WebsiteChange.objects.update(checked={"passed": True})
        self.assertEqual((self.look()["state"], self.look()["pages"]), ("done", []))
        self.assertIsNotNone(self.start())
        self.tried(self.worker.claim())
        WebsiteChange.objects.exclude(state="dropped").update(checked={"passed": True, "pages": []})         # And none could be.
        self.assertIsNone(self.start(), "once is enough")

    def test_it_is_tried_with_the_day_that_a_press_of_today_asks_for(self):
        """Its page says that day. So the press finds the files it needs, and their website is not built a second time while they wait."""
        for number, (zone, day) in enumerate((("", "2026-12-24"), ("America/New_York", "2026-12-23"))):
            OrganizationContentConfig.objects.filter(organization=self.website.organization).update(default_timezone=zone)
            with self.subTest(zone), patch.object(publishing.timezone, "now", return_value=datetime.fromisoformat("2026-12-23T21:30:00+00:00")):
                self.assertEqual(self.start(article=f"article-{number}").request["articles"][0]["date"], day)

    def test_an_older_version_that_waits_is_not_tried_any_more(self):
        self.start()
        working = self.worker.claim()
        self.start("v2")
        self.assertFalse(self.worker.beat(working).json()["go_on"])
        self.worker.finish(working, "cancelled")
        self.start("v3")
        self.start("v1", article="article-2")
        self.assertEqual([(job.about, job.state) for job in WebsiteJob.objects.order_by("created_at")],
                         [(["article-1:v1"], "cancelled"), (["article-1:v2"], "cancelled"), (["article-1:v3"], "queued"), (["article-2:v1"], "queued")])

    def test_a_change_to_a_live_article_brings_the_one_that_is_there(self):
        queue.ask(self.website, WebsiteJob.PUBLISH, about=["article-1:v1"], request={"articles": [package()]})
        self.worker.finish(self.worker.claim(), "done", changes=[change(state="live")])
        self.assertIsNone(self.start(), "this version is on the website")
        self.start("v2")
        self.assertEqual(self.worker.claim()["request"]["live"], {"article-1": package()})

    def test_when_there_is_nothing_to_try(self):
        queue.ask(self.website, WebsiteJob.PUBLISH, about=["article-1:v1"], request={"articles": [package()]})
        self.assertIsNone(self.start(), "a publish looks for itself")
        self.assertIsNone(self.start("v2"))
        queue.ask(self.website, WebsiteJob.DISCONNECT)
        self.assertIsNone(self.start(article="article-2"), "they are leaving")
        for site in (website(founder(), ready=False), website(founder(), state="revoked")):
            self.assertIsNone(start_check(site, package()))
        self.assertEqual(WebsiteJob.objects.filter(kind="check").count(), 0)

    def test_what_was_dropped_or_taken_out_is_tried_again(self):
        self.start()
        self.tried(self.worker.claim())
        for state in ("dropped", "taken_back"):
            WebsiteChange.objects.update(state=state)
            self.assertEqual(self.look()["state"], "")
        self.assertIsNotNone(self.start())
        later(minutes=5)


@override_settings(ROO_API_KEY=KEY)
class AnotherDesign(TestCase):
    """Somebody reads an article, and the founder may have changed how their website looks since we kept that."""

    def setUp(self):
        self.founder = founder()
        self.website, self.elsewhere, self.worker = website(self.founder), website(self.founder), Worker()

    def minutes_later(self, minutes):
        WebsiteJob.objects.update(updated_at=timezone.now() - timedelta(minutes=minutes))

    def previews(self):
        return WebsiteJob.objects.filter(connection=self.website, about=["preview"])

    def test_a_worker_looks_and_what_it_finds_is_kept(self):
        self.assertTrue(renew_look(self.website))
        self.assertTrue(renew_look(self.website), "nobody knows yet")
        job = self.worker.claim()
        self.assertEqual((job["kind"], job["request"], job["website"]["id"]), ("check", {"preview": True}, str(self.website.pk)))
        self.assertTrue(renew_look(self.website))
        self.worker.finish(job, "done", setup={"facts": {"look_of": {"commit": "c2", "their_code": "d2"}}, "look": packed(page=b"new")})
        setup = WebsiteSetup.objects.get(pk=self.website.pk)
        self.assertEqual((setup.facts, unpacked(setup.look)), ({"host": "vercel", "look_of": {"commit": "c2", "their_code": "d2"}}, {"page": b"new"}))
        self.assertEqual((setup.method_version, setup.prepared_at), (1, None), "the steps for an article are as they were")
        self.assertFalse(renew_look(self.website))
        self.assertEqual(self.previews().count(), 1, "somebody just looked")
        self.minutes_later(4)
        self.assertTrue(renew_look(self.website))
        self.assertNotEqual(str(self.previews().get().pk), job["id"], "the one before says nothing any more, and there may be many readers")

    def test_only_a_website_that_is_ready_has_a_look(self):
        for site in (website(founder(), ready=False), website(founder(), state="revoked"), website(founder(), state="disconnected")):
            self.assertFalse(renew_look(site))
        queue.ask(self.website, WebsiteJob.DISCONNECT)
        self.assertFalse(renew_look(self.website), "they are leaving")
        self.assertFalse(WebsiteJob.objects.filter(kind="check").exists())

    def test_a_website_that_is_being_prepared_gets_one_with_the_rest(self):
        """An article is written and read meanwhile, and its page waits for that."""
        site = website(self.founder, ready=False)
        queue.ask(site, WebsiteJob.CONNECT)
        self.assertEqual((state_of(site)["state"], renew_look(site)), ("getting_ready", True))
        self.assertFalse(WebsiteJob.objects.filter(kind="check").exists(), "nothing extra is asked for")
        WebsiteJob.objects.update(state="needs_founder", problem="no_public_site")
        self.assertEqual((state_of(site)["state"], renew_look(site)), ("needs_you", False), "that may take days")

    def test_whoever_pressed_a_button_goes_first(self):
        """On any website, because the same worker does it. The look is taken afterwards."""
        written = Written()
        article = written.write("How to pitch")

        def publish_here():
            with patch.object(publishing, "_written", return_value=written):
                publishing.press(self.website.organization, self.founder, articles=[{"id": str(article.pk), "version": article.version}])

        for name, press in (("publish_here", publish_here), *((kind, partial(queue.ask, self.elsewhere, kind)) for kind in ("publish", "remove", "disconnect"))):
            with self.subTest(name):
                WebsiteJob.objects.all().delete()
                renew_look(self.website)
                job = self.worker.claim()
                self.assertTrue(self.worker.beat(job).json()["go_on"])
                press()
                self.assertFalse(self.worker.beat(job).json()["go_on"])
                self.worker.finish(job, "cancelled")
                self.assertTrue(renew_look(self.website))
                pressed, look = self.worker.claim(), self.previews().get()
                self.assertEqual((pressed["kind"], look.state), (name.partition("_")[0], "queued"))
                self.worker.finish(pressed, "done")
                self.assertEqual(self.worker.claim()["id"], str(look.pk))

    def test_it_goes_on_beside_what_nobody_can_begin_with_yet(self):
        """Their host is at work on a change of ours, and the one after it has to wait. Making way for that would never end."""
        for article in ("article-1", "article-2"):
            queue.ask(self.elsewhere, WebsiteJob.PUBLISH, about=[f"{article}:v1"])
        queue.ask(self.elsewhere, WebsiteJob.CHECK, about=["article-3:v1"])
        self.worker.finish(self.worker.claim(), "later", again_in=600)
        renew_look(self.website)
        WebsiteJob.objects.filter(kind="check", connection=self.elsewhere).update(state="done")
        job = self.worker.claim()
        self.assertEqual(job["request"], {"preview": True})
        self.assertTrue(self.worker.beat(job).json()["go_on"])
        # Move the other queue forward while the active worker still has its lease.
        from django.utils import timezone
        WebsiteJob.objects.filter(connection=self.elsewhere, kind=WebsiteJob.PUBLISH).update(not_before=timezone.now())
        self.assertFalse(self.worker.beat(job).json()["go_on"], "now somebody can")

    def test_a_design_from_another_folder_is_not_kept(self):
        renew_look(self.website)
        job = self.worker.claim()
        connecting.press(self.website, self.founder, folder="apps/web")
        self.worker.finish(job, "done", setup={"facts": {"look_of": {"commit": "c2"}}, "look": packed(page=b"of the folder before")})
        setup = WebsiteSetup.objects.get(pk=self.website.pk)
        self.assertEqual((self.previews().get().state, setup.look, setup.facts), ("cancelled", None, {}))

    def test_it_costs_nothing_and_nobody_gets_a_letter(self):
        renew_look(self.website)
        with patch.object(queue, "money_is_spent", return_value=True):
            job = self.worker.claim()
        self.worker.finish(job, "needs_founder", problem="reconnect_github")
        with patch("content_factory.founder_transitions.notify_website_work") as letter:
            tell.sweep(timezone.now() + timedelta(minutes=5))
        letter.assert_not_called()
        self.assertEqual((state_of(self.website)["state"], renew_look(self.website)), ("needs_you", False), "the screens say it")

    def test_one_that_we_could_not_do_is_tried_again_for_the_next_reader(self):
        renew_look(self.website)
        self.worker.finish(self.worker.claim(), "needs_us", problem="needs_a_person")
        self.assertFalse(renew_look(self.website), "the page doesn't wait for it")
        self.minutes_later(4)
        self.assertTrue(renew_look(self.website))
        self.assertEqual((self.previews().get().state, self.worker.claim()["request"]), ("queued", {"preview": True}))

    def test_a_check_of_an_article_waits_for_it_and_goes_on_beside_a_press_elsewhere(self):
        renew_look(self.website)
        job = self.worker.claim()
        start_check(self.website, package(), self.founder)
        self.assertTrue(self.worker.beat(job).json()["go_on"], "nobody waits for a check")
        self.worker.finish(job, "done")
        check = self.worker.claim()
        self.assertEqual(check["request"]["articles"][0]["article_id"], "article-1")
        queue.ask(self.elsewhere, WebsiteJob.PUBLISH)
        self.assertTrue(self.worker.beat(check).json()["go_on"], "what it found so far has cost something")
