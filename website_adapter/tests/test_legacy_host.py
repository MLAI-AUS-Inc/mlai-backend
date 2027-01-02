"""A host still owes a founder the setup-only publication they already merged."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import connecting, directory, legacy_host, queue
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import KEY, change, later
from .test_publishing import _Startup


@override_settings(ROO_API_KEY=KEY)
class LegacyHostTests(_Startup, TestCase):
    def setUp(self):
        self.begin(host="lovable")
        page = change("setup", made={"addresses": ["/blog"], "words": {"/blog": ["All our stories"]},
                                     "files": change()["made"]["files"]})
        self.record(page)
        self.key = page["id"]
        self.assertEqual(self.app.press(page=self.key).status_code, 202)
        job = self.worker.claim("publish")
        self.worker.beat(job, step="Going live")
        self.url = "https://example.test/blog"
        receipt = {"commit": "c123", "published_as": "ada"}
        sent = {"branch": "main", "merged": "c123", "landed": {self.key: receipt}}
        self.saved = {"author": "ada", "sender": {"there": {"sent": sent}}}
        self.result = {"merged": True, "opened": False, "links": {self.key: self.url}, "published_as": "ada"}
        self.assertEqual(self.worker.finish(job, "needs_founder", problem="press_publish_at_host", again_in=3600,
            saved=self.saved, result=self.result, changes=[{"id": self.key, "state": "live", "landed": receipt}]).status_code, 200)
        self.item = WebsiteJob.objects.get(pk=job["id"])
        self.setup = WebsiteSetup.objects.get(pk=self.website.pk)
        self.row = WebsiteChange.objects.get(pk=self.key)
        self.enterContext(override_settings(WEBSITE_GITHUB_CONNECTION_V1=True, ARTICLES_DIRECTORY_V1_ENABLED=True,
                                            ARTICLES_DIRECTORY_EMPTY_ENABLED=True))

    def claim(self):
        later(seconds=3601)
        reply = self.worker.post("claim/", kinds=["publish"], capabilities=["directory_v1", "github_v1"])
        self.assertEqual(reply.status_code, 200, reply.content)
        job = reply.json()["job"]
        self.assertEqual(job["request"], {"setup": self.key, "articles": [], "there_again": True})
        self.assertEqual(job["saved"], {})
        return job

    def sighting(self):
        return {"id": self.key, "landed": {"seen_live_at": timezone.now().isoformat(), "address": self.url}}

    def waiting(self, reason="press_publish_at_host"):
        self.item.refresh_from_db()
        self.row.refresh_from_db()
        self.assertEqual(self.item.state, "needs_founder")
        self.assertEqual(self.item.problem, reason)
        self.assertEqual(self.item.step, "Going live")
        self.assertEqual(self.item.saved, self.saved)
        self.assertEqual(self.item.result, self.result)
        self.assertIsNotNone(self.item.not_before)
        self.assertNotIn("seen_live_at", self.row.landed)

    def test_only_a_real_sighting_completes_the_legacy_visit_without_an_approval(self):
        view = directory.read(self.website.organization, self.founder, self.company)
        self.assertEqual(view["progress"]["phase"], "awaiting_host")
        self.assertEqual(view["release"]["state"], "none")
        self.assertEqual(view["actions"], [])
        job = self.claim()
        with patch("website_adapter.access.key_for", return_value=SimpleNamespace(token="read", seconds=60, workflows=False)) as key:
            self.assertNotIn("token", self.worker.post(job["id"] + "/token/", write=True).json())
            key.assert_not_called()
            self.assertEqual(self.worker.post(job["id"] + "/token/", write=False).json()["token"], "read")
            self.assertFalse(key.call_args.kwargs["write"])
        sighting = self.sighting()
        self.assertTrue(self.worker.beat(job, saved={"sender": None}, changes=[sighting]).json()["go_on"])
        self.row.refresh_from_db()
        self.assertNotIn("seen_live_at", self.row.landed)
        result = {"links": self.result["links"], "opened": True, "published_as": ""}
        self.assertEqual(self.worker.finish(job, "done", result=result, changes=[sighting]).status_code, 200)
        self.row.refresh_from_db()
        self.item.refresh_from_db()
        self.setup.refresh_from_db()
        self.assertEqual(self.item.state, "done")
        self.assertEqual(self.item.result, {**self.result, "opened": True})
        self.assertEqual(self.row.landed["commit"], "c123")
        self.assertTrue(self.row.landed["seen_live_at"])
        self.assertNotIn("directory_verified", self.row.landed)
        self.assertNotIn("_directory_v1", self.setup.facts)
        self.assertEqual(WebsiteJob.objects.filter(kind="publish").count(), 1)

    def test_no_acknowledgement_or_timeout_loses_the_previous_receipt_or_host_instruction(self):
        WebsiteJob.objects.filter(pk=self.item.pk).update(problem="publish_it_yourself")
        job = self.claim()
        self.worker.finish(job, "done", result={"opened": False}, saved={"sender": None})
        self.waiting("publish_it_yourself")
        job = self.claim()
        WebsiteJob.objects.filter(pk=self.item.pk).update(lease_until=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(queue.claim(self.worker.name, ["publish"], capabilities=["directory_v1", "github_v1"]))
        self.waiting("publish_it_yourself")
        job = self.claim()
        self.assertFalse(self.worker.beat(job, changes=[{"id": self.key, "state": "taken_back"}]).json()["go_on"])
        self.worker.finish(job, "done", result={**self.result, "opened": True},
                           changes=[{**self.sighting(), "state": "taken_back"}])
        self.waiting("publish_it_yourself")
        self.assertEqual(self.row.state, "live")

    def reconnect(self):
        """As after GitHub's sign-in with another grant for the same repository."""
        connecting.linked_again(self.website, self.founder, branch="main", changed=True)

    def test_a_host_that_never_shows_the_page_does_not_keep_the_founder_from_reconnecting(self):
        WebsiteJob.objects.filter(pk=self.item.pk).update(problem="publish_it_yourself")
        self.reconnect()
        self.item.refresh_from_db()
        self.row.refresh_from_db()
        self.assertEqual(self.item.state, "cancelled")
        self.assertEqual((self.row.state, self.row.landed["commit"]), ("live", "c123"), "what is in their code stays on the list")
        self.assertEqual([job.state for job in self.jobs("connect")], ["queued"])
        with patch("website_adapter.destination.fresh_grant", return_value=True):
            job = self.worker.post("claim/", kinds=["connect"], capabilities=["directory_v1", "github_v1"]).json()["job"]
        self.assertEqual([each["id"] for each in job["changes"]], [self.key], "the new look at their website begins with it")

    def test_nobody_waits_for_a_worker_that_only_opens_the_page(self):
        job = self.claim()
        self.reconnect()
        self.assertFalse(self.worker.beat(job).json()["go_on"])
        self.worker.finish(job, "done", result={**self.result, "opened": True}, changes=[self.sighting()])
        self.item.refresh_from_db()
        self.row.refresh_from_db()
        self.assertEqual((self.item.state, self.row.state), ("cancelled", "live"))
        self.assertNotIn("seen_live_at", self.row.landed)
        self.assertEqual([job.state for job in self.jobs("connect")], ["queued"])

    def test_what_is_not_in_their_code_yet_still_comes_first(self):
        jobs, rows = WebsiteJob.objects.filter(pk=self.item.pk), WebsiteChange.objects.filter(pk=self.key)
        for name, records, values in (("an open proposal", jobs, {"result": {**self.result, "merged": False}}),
                                      ("a worker that may write", jobs, {"state": "working"}),
                                      ("a second page", jobs, {"about": [*self.item.about, "article-2:v1"]}),
                                      ("no commit", rows, {"landed": {}}), ("not in yet", rows, {"state": "publishing"})):
            with self.subTest(name), transaction.atomic():
                records.update(**values)
                with self.assertRaises(connecting.CantConnect), transaction.atomic():
                    self.reconnect()
                self.assertEqual(self.jobs("connect"), [])
                transaction.set_rollback(True)

    def test_new_target_cannot_inherit_an_earlier_visit(self):
        job = self.claim()
        self.website.branch = "another"
        self.website.save(update_fields=["branch"])
        self.worker.finish(job, "done", result={**self.result, "opened": True}, changes=[self.sighting()])
        self.waiting()
        later(seconds=3601)
        self.assertIsNone(queue.claim("worker", ["publish"], capabilities=["directory_v1", "github_v1"]))

    def test_a_different_or_unfinished_job_never_becomes_a_visitor_check(self):
        def allowed():
            return legacy_host.target(self.item, self.website, self.setup, [self.row])

        self.assertTrue(allowed())
        for change in ({"merged": False}, {"published_as": ""}, {"links": {self.key: self.url + "/another"}}):
            self.item.result = {**self.result, **change}
            self.assertFalse(allowed())
        self.item.result = self.result
        for field, value in (("articles", [{"id": "article"}]), ("directory_v1", {}), ("reconcileOnly", True)):
            self.item.request[field] = value
            self.assertFalse(allowed())
            self.item.refresh_from_db()
        self.row.state = "taken_back"
        self.assertFalse(allowed())
