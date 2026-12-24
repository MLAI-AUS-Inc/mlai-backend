"""An article on a copy of the website, before anybody presses Publish."""
from datetime import datetime
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from content_factory.models import OrganizationContentConfig

from .. import check_for, publishing, queue, start_check
from ..models import WebsiteChange, WebsiteJob
from .support import KEY, Worker, change, founder, later, website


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
        shown = [{"page": "/blog/one", "width": "phone", "address": "website-adapter/a/b/one.jpg"}]
        self.worker.finish(job, "done", changes=[change(article_version=version, check={"passed": True, "remarks": ["The table scrolls on a phone"], "pictures": shown}, **row)])

    def test_what_a_look_shows(self):
        job = self.start()
        self.assertEqual((job.kind, job.about, job.asked_by), ("check", ["article-1:v1"], self.user))
        self.assertEqual(self.start().pk, job.pk, "it is on its way")
        self.assertIsNone(check_for(self.website, "article-1", "v1"))
        claimed = self.worker.claim()
        self.assertEqual((claimed["request"]["articles"], claimed["request"]["live"]), ([{**package(), "date": publishing.day_of(self.website.organization)}], {}))
        self.tried(claimed)
        self.assertEqual(check_for(self.website, "article-1", "v1"), {
            "address": "/blog/one", "remarks": ["The table scrolls on a phone"],
            "pictures": [{"page": "/blog/one", "width": "phone", "link": "https://signed.test/website-adapter/a/b/one.jpg"}]})
        self.assertIsNone(self.start(), "nothing is left to try")
        self.assertIsNone(check_for(self.website, "article-1", "v2"))
        self.assertIsNotNone(self.start("v2"))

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
            self.assertIsNone(check_for(self.website, "article-1", "v1"))
        self.assertIsNotNone(self.start())
        later(minutes=5)
