"""Their pictures are looked at by a worker that can, when nobody waits for anything else, and no person has to hear about it."""
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from .. import own_pictures, queue, tell
from ..models import WebsiteJob, WebsiteSetup
from .support import KEY, Worker, founder, website

PLAN = {"kind": "Bright photo", "light": "Daylight", "shows": ["a dog"], "people": "Nobody", "framing": "Close", "leaves_out": "Screens",
        "in_short": "bright photos of dogs", "search": "dog"}


class Able(Worker):
    """A worker that can see pictures."""

    def post(self, path, **body):
        return super().post(path, **{**({"capabilities": [queue.CAN_SEE_PICTURES]} if "kinds" in body else {}), **body})


@override_settings(ROO_API_KEY=KEY, WEBSITE_ADAPTER_DAILY_USD=10)
class OwnPictures(TestCase):
    def setUp(self):
        self.founder = founder()
        self.website = website(self.founder)
        self.worker, self.older = Able(), Worker("worker-2")

    def found(self, **found):
        WebsiteSetup.objects.filter(connection=self.website).update(facts={"host": "vercel", "pictures": found})

    def job(self):
        return WebsiteJob.objects.get(about=[queue.PICTURES])

    def test_only_a_worker_that_can_takes_it_and_what_it_finds_is_kept(self):
        self.assertTrue(own_pictures.look(self.website))
        self.assertTrue(own_pictures.look(self.website), "and it is asked for once")
        self.assertIsNone(self.older.claim())
        job = self.worker.claim()
        self.assertEqual(job["request"], {"pictures": True})
        self.worker.finish(job, "done", setup={"facts": {"pictures": {"found": "style", "plan": PLAN}}}, usd=0.06)
        self.assertEqual(own_pictures.seen(self.website)["plan"], PLAN)
        self.assertEqual(WebsiteSetup.objects.get(connection=self.website).facts["host"], "vercel")

    def test_it_is_looked_at_again_when_it_is_time_and_at_most_once_a_day(self):
        self.found(found="too_few", again=(timezone.now() + timedelta(days=3)).isoformat())
        self.assertFalse(own_pictures.look(self.website))
        self.found(found="too_few", again=(timezone.now() - timedelta(days=3)).isoformat())
        self.assertTrue(own_pictures.look(self.website))
        self.worker.finish(self.worker.claim(), "cancelled")
        self.assertFalse(own_pictures.look(self.website))
        self.assertFalse(own_pictures.look(self.website, connected=True), "we know something about this website already")
        self.found()
        self.assertTrue(own_pictures.look(self.website, connected=True))

    def test_everything_else_goes_first(self):
        own_pictures.look(self.website)
        check = queue.ask(website(self.founder), WebsiteJob.CHECK, about=["article-1:v1"], user=self.founder)
        self.assertEqual(self.worker.claim()["id"], str(check.pk))

    def test_it_makes_way_for_other_work_on_the_same_website_and_goes_on_after_it(self):
        own_pictures.look(self.website)
        job = self.worker.claim()
        self.assertTrue(self.worker.beat(job).json()["go_on"])
        check = queue.ask(self.website, WebsiteJob.CHECK, about=["article-1:v1"], user=self.founder)
        self.assertFalse(self.worker.beat(job).json()["go_on"])
        self.worker.finish(job, "cancelled")
        self.assertEqual(self.worker.claim()["id"], str(check.pk))
        self.assertEqual(self.job().state, "queued")

    def test_it_waits_while_the_website_is_being_connected_or_left(self):
        queue.ask(self.website, WebsiteJob.CONNECT, user=self.founder)
        self.assertFalse(own_pictures.look(self.website))
        queue.ask(self.website, WebsiteJob.DISCONNECT, user=self.founder)
        self.assertFalse(own_pictures.look(self.website))

    def test_it_counts_as_money_and_nobody_reads_that_it_waits_for_tomorrow(self):
        own_pictures.look(self.website)
        with override_settings(WEBSITE_ADAPTER_DAILY_USD=0):
            self.assertIsNone(self.worker.claim())
        WebsiteJob.objects.create(connection=website(self.founder), kind=WebsiteJob.CHECK, state="done", usd=11)
        self.assertEqual(queue.begins_tomorrow(self.job()), "")
        self.assertEqual(queue.minutes_in_line(self.job()), 0)

    def test_no_person_has_to_do_anything_when_it_comes_to_nothing(self):
        own_pictures.look(self.website)
        WebsiteJob.objects.update(created_at=timezone.now() - timedelta(hours=3), updated_at=timezone.now() - timedelta(hours=3))
        self.assertFalse(queue.nobody_came(20).exists())
        for _ in range(queue.MOST_FAILURES):
            WebsiteJob.objects.update(not_before=None)
            self.worker.finish(self.worker.claim(), "again", words="It broke")
        self.assertEqual(self.job().state, "cancelled")
        WebsiteJob.objects.all().delete()
        own_pictures.look(self.website)
        self.worker.finish(self.worker.claim(), "needs_us", problem="needs_a_person")
        self.assertEqual(self.job().state, "cancelled")
        self.assertEqual(tell.sweep()["told"], 0)
