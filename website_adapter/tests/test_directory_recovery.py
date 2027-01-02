"""Adverse interleavings at the founder and worker HTTP boundaries. All providers are simulated."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone

from founder_tools import membership

from .. import connecting, directory, granted, older_screens, tell, trying
from ..directory_contract import CAPABILITY, PRIVATE, corroborated, digest, verified
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import App, Worker, change, founder
from .test_directory import ARTICLE, DECIDE, HOME, LIST, OPTIONS, PUBLISH, WEBSITE, Fixture, scope

PR = "https://github.com/ada/site/pull/12"


def report(job):
    """An empty release with ordinary and fresh evidence, as sent by directory_visits.observe."""
    proof = {"url": LIST, "state": "verified", "checkedAt": timezone.now().isoformat(), "role": "list",
             "canonical": True, "fresh": True, "empty": True}
    page = {"address": "/news", "words": ["No posts yet"], "evidence": {"role": "list", "empty": True, "links": []}}
    return {"opened": True, "directory": {**scope(job), "release": {"state": "verified", "landed": True, "targets": [proof],
            "pages": [page], "intent": "empty", "releaseId": job["request"][CAPABILITY]["releaseId"]}}}


@override_settings(**OPTIONS)
class Recovery(Fixture, TestCase):
    def test_directory_article_check_never_runs_legacy_discovery(self):
        self.connect()
        with patch("website_adapter.queue.older.look_back", return_value={"look_back": {"articles": []}}) as legacy:
            self.real()
        legacy.assert_not_called()

    def test_discovery_targets_require_the_actual_article_or_empty_listing(self):
        now = timezone.now()
        plan = {"releaseId": "r1", "intent": "with_article", "checked": {"articleUrl": ARTICLE, "version": "v1"},
                "proposal": {"destination": {"list": LIST, "resolved": HOME}, "discovery": ["/feed.xml"],
                             "effects": {"discovery": [HOME + "/feed.xml"]}}}
        pages = [{"address": "/news", "evidence": {"role": "list", "links": ["/news/one"]}},
                 {"address": "/news/one", "words": ["Title", "Article paragraph"],
                  "evidence": {"role": "article", "expectedVersion": "v1"}},
                 {"address": "/feed.xml", "evidence": {"role": "discovery", "links": ["/news/one"]}}]
        targets = [{"url": HOME + page["address"], "role": page["evidence"]["role"], "state": "verified",
                    "canonical": True, "fresh": True, "expectedVersion": "v1", "checkedAt": now.isoformat()} for page in pages]
        result = {"releaseId": "r1", "intent": plan["intent"], "pages": pages, "targets": targets, "state": "verified", "landed": True}
        self.assertTrue(verified(plan, result, now, now))
        pages[-1]["evidence"]["links"] = ["/news"]
        self.assertFalse(verified(plan, result, now, now))
        targets.pop()
        self.assertFalse(verified(plan, result, now, now))

    def test_legacy_pre_directory_timestamp_is_not_current_proof_or_approval(self):
        self.connect(kind="existing")
        WebsiteChange.objects.create(connection=self.connection, number=2, kind="article", article_id=str(self.article.pk),
                                     article_version=self.article.version, state="live",
                                     landed={"seen_live_at": timezone.now().isoformat(), "address": ARTICLE})
        current = self.app.see(self.article)
        self.assertNotEqual(current["state"], "live")
        self.assertFalse(current["liveVersion"])
        preview = trying.seen(self.connection, str(self.article.pk), self.article.version)
        self.assertTrue(preview["in_code"])
        self.assertFalse(preview["live"])
        self.article.version = "v2"
        self.assertNotIn("Live", self.app.see(self.article)["label"])
        self.assertEqual(self.get()["review"]["state"], "awaiting_review")

    def publish(self):
        self.connect()
        self.accept()
        receipt = self.send(PUBLISH, self.release("empty"), 202)["receipt"]
        job = self.claim("publish")
        self.assertEqual(receipt["jobId"], job["id"])
        return job

    def merged(self):
        return [{"id": self.setup["id"], "state": "live", "landed": {"commit": "merged", "address": LIST}}]

    def finish(self, job):
        answer = self.worker.finish(job, "done", changes=self.merged(), result=report(job))
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(self.get()["release"]["state"], "verified")

    def test_unknown_requires_exact_independent_mapping_for_this_project(self):
        site = {"requested": HOME + "/shop", "resolved": HOME + "/shop", "branch": "main", "folder": "app", "repositoryId": "42"}
        proof = {"state": "unknown", "checkedAt": timezone.now().isoformat(),
                 "deployment": {**site, "url": site["resolved"], "verified": True}}
        self.assertTrue(corroborated(proof, site))
        for field, value in (("branch", "new"), ("folder", "apps"), ("repositoryId", "43"),
                             ("url", HOME), ("url", "https://another.test/shop"), ("verified", 1)):
            bad = {**proof, "deployment": {**proof["deployment"], field: value}}
            self.assertFalse(corroborated(bad, site))
        self.assertFalse(corroborated(proof, {**site, "requested": HOME + "/other"}))
        self.connect(comparison="unknown")
        self.send(DECIDE, self.say("recheck"), 202)
        current = self.connect(comparison="unknown", again=True)
        self.assertEqual(current["actions"], [{"action": "correct_source", "navigationOnly": True}, {"action": "recheck"}])
        self.send(DECIDE, self.say("confirm_destination"), 409)
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_capacity_and_delayed_heartbeat_have_one_job_and_no_email_promise(self):
        connecting.start_over(self.connection, self.user)
        with self.settings(WEBSITE_ADAPTER_DAILY_USD=0, MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=False):
            self.assertEqual(self.worker.post("claim/", kinds=["connect"], capabilities=[CAPABILITY]).status_code, 204)
            queued = self.get()
            self.assertEqual((queued["progress"]["phase"], queued["actions"]), ("delayed", []))
            self.assertNotIn("tell you", self.app.website()["words"])
        job = self.claim("connect")
        self.worker.beat(job, step="Checking the list")
        WebsiteJob.objects.filter(pk=job["id"]).update(updated_at=timezone.now() - timedelta(minutes=25))
        self.assertEqual(self.get()["progress"]["jobId"], queued["progress"]["jobId"])
        progress = self.get(PUBLISH)["progress"]
        self.assertEqual((progress["phase"], progress["step"], progress["actor"]), ("delayed", "Checking the list", "mlai"))
        self.assertEqual(directory.summary_for(self.company.organization, self.user, self.company)["progress"]["phase"], "delayed")
        self.assertEqual(WebsiteJob.objects.count(), 1)

    def test_feedback_lost_response_old_callback_and_preserved_history(self):
        old = self.connect()
        decision = self.accept()
        first = WebsiteJob.objects.get(kind="connect")
        before = self.written.package_of(self.article)
        body = self.say("feedback", note="Make headings shorter")
        receipt = self.send(DECIDE, body, 202)["receipt"]
        self.assertEqual(self.send(DECIDE, body, 202)["receipt"], receipt)
        self.send(DECIDE, {**body, "note": "Different text"}, 409)
        after = self.connect(again=True)
        self.worker.finish({"id": str(first.pk)}, "done", result=first.result)
        self.assertNotEqual(old["revision"], after["revision"])
        self.assertEqual(self.get()["revision"], after["revision"])
        self.send(DECIDE, {**decision, "requestId": str(uuid4())}, 409)
        self.assertEqual(self.written.package_of(self.article), before)
        self.assertEqual(WebsiteSetup.objects.get().facts[PRIVATE]["history"][-1]["accepted"]["previewId"], decision["previewId"])
        self.assertEqual(WebsiteJob.objects.count(), 2)

    def test_legacy_unknown_command_and_malformed_empty_scope_are_refused(self):
        self.send(WEBSITE, {**self.base, "action": "unknown"}, 400)
        self.assertFalse(WebsiteJob.objects.exists())
        self.connect()
        self.accept()
        body = self.release("empty")
        for field in ({"articles": None}, {"articles": {}}, {"day": False}):
            self.send(PUBLISH, {**body, **field}, 400)
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_removed_approver_blocks_token_then_a_current_manager_can_review_the_same_design(self):
        membership.activate_new_company(self.company, self.user)
        other = founder("replacement")
        membership.admit(self.company, other, source="creation")
        app = App(other, self.company)
        self.connect()
        original = self.accept()
        body = self.release("empty")
        self.send(PUBLISH, body, 202, app)
        job = self.claim("publish")
        self.company.memberships.filter(user=self.user).update(removed_at=timezone.now())
        with patch("website_adapter.access.key_for") as provider:
            self.assertEqual(self.worker.post(job["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
            provider.assert_not_called()
        self.worker.finish(job, "cancelled", result={"look_again": True})
        self.send(PUBLISH, {**body, "requestId": str(uuid4())}, 409, app)
        self.send(DECIDE, {**original, "requestId": str(uuid4())}, 200, app)
        self.send(PUBLISH, {**body, "requestId": str(uuid4())}, 202, app)
        self.assertEqual(WebsiteSetup.objects.get().facts[PRIVATE]["accepted"]["by"], other.pk)

    def test_repository_transfer_stops_original_lease_and_stale_callback_keeps_only_exact_landing(self):
        job = self.publish()
        old = self.get()["revision"]
        self.worker.beat(job, saved={"sender": {"there": {"sent": {"head": "sent", "link": PR}}}})
        with patch("website_adapter.granted.access.key_for") as provider:
            granted.heard_from_github("repository", {"action": "transferred", "repository": {"id": 42, "full_name": "new/site"}})
            self.assertFalse(provider.call_args.kwargs["write"])
            self.assertEqual(self.worker.post(job["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
        answer = self.worker.finish(job, "done", changes=[*self.merged(), change("setup", state="live", landed={"commit": "invented"})],
                                    setup={"facts": {"address": "https://wrong.test"}}, result=report(job))
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(WebsiteChange.objects.count(), 1)
        self.assertEqual(WebsiteChange.objects.get().landed["commit"], "merged")
        self.assertNotIn("seen_live_at", WebsiteChange.objects.get().landed)
        self.assertEqual(WebsiteSetup.objects.get().facts["address"], HOME)
        self.assertEqual(WebsiteJob.objects.get(pk=job["id"]).link, PR)
        self.assertNotEqual(self.get()["revision"], old)
        self.assertEqual(self.get()["review"]["state"], "superseded")
        self.assertNotEqual(older_screens.articles_page(self.connection)["articlesPage"], "verified")

    def test_protected_branch_and_closed_pr_retain_the_link_without_false_success(self):
        job = self.publish()
        change_in_progress = {"id": self.setup["id"], "state": "publishing"}
        self.worker.finish(job, "needs_founder", changes=[change_in_progress], problem="needs_review_on_github", link=PR)
        wait = self.get()
        self.assertEqual((wait["progress"]["phase"], wait["progress"]["actor"], wait["release"]["link"]),
                         ("awaiting_github", "publisher", PR))
        self.assertEqual(wait["actions"], [])
        WebsiteJob.objects.filter(pk=job["id"]).update(not_before=timezone.now())
        again = self.claim("publish")
        self.assertEqual(again["id"], job["id"])
        self.worker.finish(again, "cancelled", result={"closed_on_github": PR}, changes=[{"id": self.setup["id"], "state": "waiting"}])
        release = self.get()["release"]
        self.assertEqual((release["state"], release["link"]), ("failed", PR))
        self.assertEqual(WebsiteJob.objects.filter(kind="publish").count(), 1)

    def test_old_attempt_cannot_promote_visibility_even_if_worker_name_is_reused(self):
        job = self.publish()
        WebsiteJob.objects.filter(pk=job["id"]).update(lease_until=timezone.now() - timedelta(seconds=1))
        resumed = self.claim("publish")
        self.assertGreater(resumed["attempts"], job["attempts"])
        answer = self.worker.finish(job, "done", changes=self.merged(), result=report(job))
        self.assertEqual(answer.status_code, 400)
        self.assertEqual(WebsiteChange.objects.get().state, "waiting")
        self.finish(resumed)

    def test_partial_proof_no_success_notification_and_no_second_publication(self):
        job = self.publish()
        reply = report(job)
        reply["directory"]["release"]["targets"][0]["canonical"] = False
        self.worker.finish(job, "done", changes=self.merged(), result=reply)
        self.assertEqual(self.get()["release"]["state"], "partial")
        self.assertEqual(self.get()["release"]["targets"][0]["state"], "unknown")
        self.assertEqual([a["action"] for a in self.get()["actions"]], ["verify"])
        with patch("website_adapter.tell._tell_founder") as sent:
            tell.sweep()
            sent.assert_not_called()
        self.assertNotEqual(older_screens.articles_page(self.connection)["articlesPage"], "verified")
        self.send(DECIDE, self.say("verify", releaseId=self.get()["release"]["releaseId"]), 202)
        retry = self.claim("publish")
        self.assertEqual(self.worker.beat(retry, changes=self.merged()).status_code, 400)
        self.assertEqual(self.worker.finish(retry, "done", setup={"facts": {"address": "https://wrong.test"}}).status_code, 400)
        self.assertEqual(self.worker.finish(retry, "done", result=report(retry)).status_code, 200)
        self.assertEqual(self.get()["release"]["state"], "verified")

    def test_verified_transfer_retains_history_but_not_live_status_or_success_alert(self):
        self.finish(self.publish())
        with patch("website_adapter.granted.access.key_for"):
            granted.heard_from_github("repository", {"action": "transferred", "repository": {"id": 42, "full_name": "new/site"}})
        self.connection.refresh_from_db()
        self.assertEqual(self.get()["release"]["state"], "none")
        self.assertEqual(self.get()["release"]["lastVerified"]["url"], LIST)
        self.assertNotEqual(self.app.see()["articlesPage"]["state"], "live")
        self.assertNotEqual(older_screens.articles_page(self.connection)["articlesPage"], "verified")
        with patch("website_adapter.tell._tell_founder") as sent:
            tell.sweep()
            sent.assert_not_called()

    def test_remove_generated_list_retires_verified_release_and_preserves_ledger(self):
        self.finish(self.publish())
        self.assertEqual(self.app.leave("remove_all").status_code, 202)
        self.assertEqual(self.get()["access"]["blocker"], "removing")
        job = self.worker.claim("remove")
        gone = change("removal", article_id="", state="live", takes_out=[self.setup["id"]])
        self.assertEqual(self.worker.finish(job, "done", changes=[gone, change("setup")]).status_code, 200)
        current = self.get()
        self.assertEqual((current["release"]["state"], current["review"]["state"]), ("none", "superseded"))
        self.assertTrue(WebsiteChange.objects.filter(pk=gone["id"]).exists())
        self.assertTrue(WebsiteChange.objects.filter(pk=self.setup["id"]).exists())
        self.assertNotEqual(older_screens.articles_page(self.connection)["articlesPage"], "verified")

    def test_disconnect_keep_and_reconnect_never_reuses_the_approval(self):
        self.finish(self.publish())
        before = self.get()
        ways = {way["does"]: way for way in self.app.leaving()["ways"]}
        self.assertEqual(ways["disconnect_keep"]["button"], "Disconnect and keep pages")
        self.assertEqual(ways["disconnect_take_out"]["button"], "Remove articles page and disconnect")
        self.assertEqual(ways["remove_all"]["button"], "Remove articles page")
        self.assertEqual(ways["remove_all"]["list"][0]["title"], "News")
        self.assertIn("stays connected", ways["remove_all"]["words"])
        self.assertEqual(self.app.leave("disconnect_keep").status_code, 202)
        self.assertEqual(self.get()["access"]["blocker"], "disconnecting")
        job = self.worker.claim("disconnect")
        self.assertTrue(job["request"]["keep_articles"])
        self.worker.finish(job, "done", result={"kept": 1})
        self.assertIsNone(directory.summary_for(self.company.organization, self.user, self.company))
        self.connection.refresh_from_db()
        connecting.linked_again(self.connection, self.user, branch="main")
        after = self.get()
        self.assertEqual((after["review"]["state"], after["release"]["state"], after["actions"]), ("preparing", "none", []))
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertTrue(WebsiteChange.objects.filter(pk=self.setup["id"], state="live").exists())

    def test_pause_crash_read_only_reconciliation_and_drain_across_workers(self):
        job = self.publish()
        checkpoint = {"reviewed_release": digest(job["request"]), "sender": {"there": {"sent": {"head": "branch", "link": PR}}}}
        self.worker.beat(job, saved=checkpoint, changes=[{"id": self.setup["id"], "state": "publishing"}])
        next_worker = Worker("worker-2")
        with self.settings(ARTICLES_DIRECTORY_WRITES_PAUSED=True):
            self.assertEqual(self.worker.post(job["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
            WebsiteJob.objects.filter(pk=job["id"]).update(lease_until=timezone.now() - timedelta(seconds=1))
            response = next_worker.post("claim/", kinds=["publish"], capabilities=[CAPABILITY])
            self.assertEqual(response.status_code, 200, response.content)
            recovered = response.json()["job"]
            self.assertTrue(recovered["request"]["reconcileOnly"])
            self.assertEqual((recovered["id"], recovered["saved"]), (job["id"], checkpoint))
            self.assertEqual(self.worker.finish(job, "done").status_code, 409)
        self.assertEqual(next_worker.post(job["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
        self.assertEqual(next_worker.beat(recovered, changes=self.merged()).status_code, 200)
        self.assertEqual(next_worker.finish(recovered, "done", result=report(recovered)).status_code, 200)
        self.assertEqual(self.get()["release"]["state"], "verified")
        self.assertEqual(WebsiteJob.objects.filter(kind="publish").count(), 1)
