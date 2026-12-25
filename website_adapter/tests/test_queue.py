"""A founder's press is never lost, never done twice, and nothing is ever half saved."""
from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch

from django.db import connection as database
from django.test import TestCase, TransactionTestCase, override_settings

from .. import queue, views
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from ..state import standing
from .support import KEY, Worker, change, founder, later, packed, seconds_until, unpacked, website

CHECK, CONNECT, DISCONNECT, PUBLISH = WebsiteJob.CHECK, WebsiteJob.CONNECT, WebsiteJob.DISCONNECT, WebsiteJob.PUBLISH


@override_settings(ROO_API_KEY=KEY)
class Queue(TestCase):
    def setUp(self):
        self.founder = founder()
        self.website = website(self.founder)
        self.worker, self.other = Worker(), Worker("worker-2")

    def ask(self, kind=PUBLISH, about=("article-1:v1",), site=None, **request):
        return queue.ask(site or self.website, kind, request=request, about=about, user=self.founder)

    def job(self):
        return WebsiteJob.objects.get()

    # --- asking

    def test_asking_twice_finds_the_same_job_until_it_ended(self):
        first = self.ask()
        self.assertEqual(self.ask().pk, first.pk)
        self.assertNotEqual(self.ask(about=("article-2:v1",)).pk, first.pk)
        self.worker.finish(self.worker.claim(), "done")
        self.assertNotEqual(self.ask().pk, first.pk)

    def test_a_disconnect_ends_all_other_work_and_nothing_new_starts(self):
        waiting, working = self.ask(CHECK), self.ask(PUBLISH)
        job = self.worker.claim()
        self.assertEqual(job["id"], str(working.pk))
        leaving = self.ask(DISCONNECT, about=())
        self.assertEqual(self.ask(DISCONNECT, about=()).pk, leaving.pk)
        with self.assertRaises(queue.Leaving):
            self.ask(PUBLISH, about=("article-2:v1",))
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "cancelled")
        self.assertFalse(self.worker.beat(job).json()["go_on"])
        self.worker.finish(job, "cancelled")
        self.assertEqual(self.worker.claim()["id"], str(leaving.pk))

    # --- claiming

    def test_a_worker_gets_all_it_needs_to_know(self):
        shown, live = change(), change(state="live", landed={"commit": "c1"})
        self.ask(articles=[{"title": "One"}])
        first = self.worker.claim()
        self.worker.finish(first, "later", changes=[shown, live], again_in=0)
        job = self.worker.claim()
        self.assertEqual(job["website"], {"id": str(self.website.pk), "repository": "ada/site", "branch": "main", "app_folder": "",
                                          "address": "https://example.test", "typed": "https://example.test"})
        self.assertEqual((job["kind"], job["request"], job["saved"]), ("publish", {"articles": [{"title": "One"}]}, {}))
        self.assertEqual((job["author"], job["others"]), ({"login": "ada-codes"}, []))
        self.assertEqual((job["setup"]["facts"], job["setup"]["method_version"]), ({"host": "vercel"}, 1))
        self.assertEqual([row["number"] for row in job["changes"]], [1, 2])
        self.assertEqual(unpacked(job["changes"][0]["contents"])["new"], b"after")
        self.assertNotIn("contents", job["changes"][1], "a job looks every few seconds, so old files are only sent when asked for")
        asked = self.worker.post(f"{job['id']}/contents/", ids=[live["id"]]).json()["contents"]
        self.assertEqual(unpacked(asked[live["id"]])["old"], b"before")

    def test_one_job_at_a_time_for_each_website(self):
        self.ask(about=("article-1:v1",))
        self.ask(about=("article-2:v1",))
        elsewhere = self.ask(site=website(self.founder))
        self.assertTrue(self.worker.claim())
        self.assertEqual(self.other.claim()["id"], str(elsewhere.pk))
        self.assertIsNone(self.other.claim())

    def test_a_founder_who_waits_goes_first(self):
        for kind in (CHECK, CONNECT, PUBLISH):
            self.ask(kind, site=website(self.founder))
        self.ask(DISCONNECT, about=(), site=website(self.founder))
        self.assertEqual([self.worker.claim()["kind"] for _ in range(4)], ["disconnect", "publish", "connect", "check"])
        self.assertIsNone(self.worker.claim())

    def test_a_worker_only_gets_what_it_can_do(self):
        self.ask(PUBLISH)
        self.assertIsNone(self.worker.claim(CONNECT, CHECK))
        self.assertTrue(self.worker.claim(PUBLISH))

    # --- a machine that dies

    def test_when_a_worker_goes_quiet_the_next_one_carries_on(self):
        self.ask()
        job = self.worker.claim()
        self.worker.beat(job, step="Going live", saved={"at": 3})
        self.assertIsNone(self.other.claim())
        later(minutes=4)
        again = self.other.claim()
        self.assertEqual((again["id"], again["saved"], again["attempts"]), (job["id"], {"at": 3}, 2))
        for answer in (self.worker.beat(job), self.worker.finish(job, "done"), self.worker.post(f"{job['id']}/token/")):
            self.assertEqual(answer.status_code, 409)
        self.assertEqual(self.job().state, "working")

    def test_a_job_that_keeps_killing_its_worker_goes_to_a_person(self):
        self.ask()
        for _ in range(5):
            self.assertTrue(self.worker.claim())
            later(minutes=4)
        self.assertIsNone(self.worker.claim())
        self.assertEqual((self.job().state, self.job().problem), ("needs_us", "our_machine"))

    # --- how a turn ends

    def test_an_answer_that_comes_twice_counts_once(self):
        self.ask()
        job, made = self.worker.claim(), change()
        for _ in range(2):
            self.assertEqual(self.worker.finish(job, "done", changes=[made], result={"link": "https://example.test/one"}).status_code, 200)
        self.worker.finish(job, "needs_us", problem="our_machine")
        self.assertEqual((self.job().state, self.job().result["link"], WebsiteChange.objects.count()), ("done", "https://example.test/one", 1))

    def test_our_own_failure_is_tried_again_with_longer_and_longer_pauses(self):
        self.ask()
        for minutes in (1, 5, 15, 60):
            self.worker.finish(self.worker.claim(), "again", words="No room", saved={"kept": True})
            job = self.job()
            self.assertEqual((job.state, job.problem, job.problem_words, job.saved), ("queued", "", "No room", {"kept": True}))
            self.assertAlmostEqual(seconds_until(job.not_before), minutes * 60, delta=5)
            later(minutes=minutes)
        self.worker.finish(self.worker.claim(), "again", words="No room")
        self.assertEqual((self.job().state, self.job().problem), ("needs_us", "our_machine"))
        queue.again(self.job(), user=self.founder)
        self.assertEqual(self.worker.claim()["attempts"], 1)

    def test_github_may_ask_for_a_longer_pause_and_never_gets_a_shorter_one(self):
        """It says "wait a minute" each time that it has had too much of us, which can go on for most of an hour."""
        self.ask()
        for asked, minutes in ((1, 1), (30, 30), (1, 15), (None, 60)):
            self.worker.finish(self.worker.claim(), "again", words="You have exceeded a secondary rate limit", again_in=asked and asked * 60)
            self.assertEqual(self.job().state, "queued")
            self.assertAlmostEqual(seconds_until(self.job().not_before), minutes * 60, delta=5)
            later(minutes=minutes)
        self.worker.finish(self.worker.claim(), "done")
        self.assertEqual(self.job().state, "done")

    def test_waiting_costs_nothing(self):
        self.ask()
        for _ in range(7):
            self.assertEqual(self.worker.claim()["attempts"], 1)
            self.worker.finish(self.job_as_sent(), "later", again_in=20)
            self.assertIsNone(self.worker.claim())
            later(seconds=21)

    def job_as_sent(self):
        return {"id": str(self.job().pk)}

    def test_a_job_that_waits_for_the_founder_looks_again_by_itself(self):
        self.ask()
        self.worker.finish(self.worker.claim(), "needs_founder", problem="needs_review_on_github", link="https://github.com/ada/site/pull/1",
                           again_in=300, words="1 review is missing")
        self.assertIsNone(self.worker.claim())
        later(minutes=5)
        job = self.worker.claim()
        self.worker.beat(job, step="Checking it with your newest code")
        self.assertEqual((self.job().problem, self.job().link), ("needs_review_on_github", "https://github.com/ada/site/pull/1"),
                         "the screen must not flicker while a job only looks again")
        self.worker.finish(job, "done")
        self.assertEqual((self.job().state, self.job().problem, self.job().link), ("done", "", ""))

    def test_a_website_that_waits_for_us_looks_whether_we_released_something(self):
        """The worker answers the same at once while nothing is new, and the founder sees nothing of that."""
        WebsiteSetup.objects.update(method_version=0)
        self.ask(CONNECT, about=())
        first = self.worker.claim()
        self.assertEqual(first["problem"], "")
        for _ in range(3):
            self.worker.finish(self.job_as_sent(), "needs_us", problem="needs_a_person", words="Our own mistake", saved={"waits_for_us": 1}, again_in=1800)
            shown = standing(self.website)[0]
            self.assertEqual((self.job().state, shown["state"]), ("needs_us", "we_are_on_it"))
            self.assertIsNone(self.worker.claim())
            later(minutes=31)
            again = self.worker.claim()
            self.assertEqual((again["problem"], again["saved"], again["attempts"]), ("needs_a_person", {"waits_for_us": 1}, 1))
            self.assertEqual(standing(self.website)[0], shown)
        self.worker.finish(again, "needs_us", problem="needs_a_person", again_in=1800)
        queue.again(self.job(), user=self.founder)
        self.assertEqual(self.worker.claim()["problem"], "", "somebody asked for another go, so it is one")

    def test_an_event_makes_a_waiting_job_look_now(self):
        self.ask()
        self.worker.finish(self.worker.claim(), "needs_founder", problem="needs_review_on_github", again_in=3000)
        self.assertEqual(queue.look_now(WebsiteJob.objects.all()), 1)
        self.assertTrue(self.worker.claim())

    # --- stopping

    def test_a_stop_reaches_a_worker_and_a_finished_job_stays_finished(self):
        self.ask()
        job = self.worker.claim()
        self.assertTrue(self.worker.beat(job).json()["go_on"])
        queue.stop(self.job())
        self.assertFalse(self.worker.beat(job).json()["go_on"])
        self.worker.finish(job, "done")
        self.assertEqual(self.job().state, "done", "it was live before it could stop")

    def test_what_was_stopped_is_not_tried_again(self):
        self.ask()
        job = self.worker.claim()
        queue.stop(self.job())
        self.worker.finish(job, "again")
        self.assertEqual(self.job().state, "cancelled")

    def test_a_stopped_job_whose_worker_died_ends(self):
        self.ask()
        self.worker.claim()
        queue.stop(self.job())
        later(minutes=4)
        self.assertIsNone(self.worker.claim())
        self.assertEqual(self.job().state, "cancelled")

    def test_a_check_makes_way_for_a_press_and_is_done_afterwards(self):
        for dies in (False, True):
            check = self.ask(CHECK, about=("article-2:v1",))
            job = self.worker.claim()
            press = self.ask(PUBLISH)
            queue.stop(WebsiteJob.objects.get(pk=check.pk), for_now=True)
            later(minutes=4) if dies else self.worker.finish(job, "cancelled")
            for expected in (press, check):
                job = self.worker.claim()
                self.assertEqual(job["id"], str(expected.pk))
                self.worker.finish(job, "done")

    # --- what is saved

    def test_what_a_worker_learnt_is_saved_field_by_field(self):
        self.ask()
        self.worker.finish(self.worker.claim(), "later", again_in=0, setup={"facts": {"articles_at": "/blog"}, "prepared_commit": "c9",
                                                                           "prepared_at": "2026-12-23T04:00:00+00:00"})
        setup = WebsiteSetup.objects.get()
        self.assertEqual((setup.facts, setup.method_version, setup.prepared_commit), ({"host": "vercel", "articles_at": "/blog"}, 1, "c9"))
        self.worker.finish(self.worker.claim(), "done", setup={"method": {"format": "mlai-method-1", "files": {}}, "look": packed(page=b"look")})
        setup.refresh_from_db()
        self.assertEqual((setup.method_version, setup.prepared_commit, unpacked(setup.look)), (2, "c9", {"page": b"look"}))

    def test_a_change_is_numbered_once_and_updated_field_by_field(self):
        self.ask()
        job, made = self.worker.claim(), change()
        self.worker.beat(job, changes=[made, change("setup")])
        self.worker.beat(job, changes=[{"id": made["id"], "state": "publishing", "landed": {"pull_request": 7}}])
        self.worker.beat(job, changes=[{"id": made["id"], "state": "live", "landed": {"commit": "c1"}}])
        row = WebsiteChange.objects.get(pk=made["id"])
        self.assertEqual((row.number, row.state, row.landed, row.article_id), (1, "live", {"pull_request": 7, "commit": "c1"}, "article-1"))
        self.assertEqual(unpacked(row.contents), {"old": b"before", "new": b"after"}, "a live picture is not kept, text is, on both sides")
        self.assertEqual(self.worker.beat(job, changes=[{"id": made["id"], "made": {}}]).status_code, 400)

    def test_what_can_not_be_saved_leaves_nothing_behind(self):
        self.ask()
        job = self.worker.claim()
        elsewhere = change()
        self.ask(site=website(self.founder))
        self.other.beat(self.other.claim(), changes=[elsewhere])
        for wrong in ({"changes": [change(), {**elsewhere, "state": "live"}]}, {"changes": [{**change(), "kind": "poem"}]}, {"problem": "bad_luck"},
                      {"changes": [change(contents="not base64")]}, {"again_in": "soon"}, {"changes": "all"}):
            answer = self.worker.finish(job, "later", setup={"facts": {"host": "netlify"}}, **wrong)
            self.assertEqual(answer.status_code, 400, wrong)
        self.assertEqual(self.worker.finish(job, "finished").status_code, 400)
        self.assertEqual(self.website.website_setup.facts, {"host": "vercel"})
        self.assertEqual((WebsiteChange.objects.filter(connection=self.website).count(), WebsiteJob.objects.get(pk=job["id"]).state), (0, "working"))

    def test_text_that_a_database_can_not_hold_loses_only_that(self):
        self.ask()
        job = self.worker.claim()
        body = json.dumps({"worker": "worker-1", "state": "needs_us", "problem": "needs_a_person", "words": "odd \x00\ud800 end",
                           "result": {"log\x00": ["\ud800é"]}})
        self.assertEqual(self.worker.http.post(f"/api/v1/website-adapter/jobs/{job['id']}/finish/", body, content_type="application/json",
                                               HTTP_X_API_KEY=KEY).status_code, 200)
        self.assertEqual((self.job().problem_words, self.job().result), ("odd ? end", {"log": ["?é"]}))

    def test_the_unfinished_work_of_a_large_website_fits(self):
        self.ask()
        self.assertEqual(self.worker.beat(self.worker.claim(), saved={"work": "x" * 11_000_000}).status_code, 200)
        self.assertEqual(len(self.job().saved["work"]), 11_000_000)
        with patch.object(views, "_MOST_BYTES", 1000):
            self.assertEqual(self.worker.beat({"id": self.job().pk}, saved={"work": "x" * 1000}).status_code, 400)

    def test_a_second_change_waits_until_the_first_is_live(self):
        first, second = self.ask(about=("article-1:v1",)), self.ask(about=("article-2:v1",))
        self.worker.finish(self.worker.claim(), "later", again_in=15)
        self.assertIsNone(self.other.claim(), "their host is still at work on the first one")
        later(seconds=16)
        self.worker.finish(self.worker.claim(), "needs_founder", problem="needs_review_on_github", again_in=300)
        self.assertEqual(self.other.claim()["id"], str(second.pk), "a review can take days, and nobody else waits for it")
        self.assertNotEqual(first.pk, second.pk)

    def test_only_our_own_service_may_ask(self):
        self.ask()
        for key in ("", "a-wrong-key"):
            self.assertIn(Worker(key=key).post("claim/", kinds=["publish"]).status_code, (401, 403))
        self.assertEqual(self.job().state, "queued")

    def test_a_worker_says_who_it_is_and_what_it_can_do(self):
        for wrong in ({"worker": ""}, {"worker": None}, {"kinds": []}, {"kinds": ["paint"]}, {"kinds": "publish"}, {"number": float("nan")}):
            self.assertEqual(self.worker.post("claim/", **{"kinds": ["publish"], **wrong}).status_code, 400, wrong)


@override_settings(ROO_API_KEY=KEY)
class AtTheSameTime(TransactionTestCase):
    """The same rules when several machines and people act in the same moment."""

    def together(self, *each):
        def alone(call):
            try:
                return call()
            finally:
                database.close()

        with ThreadPoolExecutor(len(each)) as threads:
            return list(threads.map(alone, each))

    def test_every_job_is_claimed_once_and_one_at_a_time_for_each_website(self):
        user = founder()
        sites = [website(user) for _ in range(4)]
        for site in sites:
            for article in range(3):
                queue.ask(site, PUBLISH, about=(f"article-{article}:v1",))
        done = []
        for _ in range(3):
            claimed = [job for job in self.together(*(Worker(f"worker-{number}").claim for number in range(8)))]
            found = [job for job in claimed if job]
            self.assertEqual(sorted(job["website"]["id"] for job in found), sorted(str(site.pk) for site in sites))
            self.together(*(lambda job=job, number=number: Worker(f"worker-{number}").finish(job, "done") for number, job in enumerate(claimed) if job))
            done += [job["id"] for job in found]
        self.assertEqual((len(done), len(set(done))), (12, 12))
        self.assertFalse(WebsiteJob.objects.exclude(state="done").exists())

    def test_two_presses_in_the_same_moment_are_one_job(self):
        site = website(founder())
        jobs = self.together(*[lambda: queue.ask(site, PUBLISH, about=("article-1:v1",)).pk] * 6)
        self.assertEqual((len(set(jobs)), WebsiteJob.objects.count()), (1, 1))
