"""A founder undoes on GitHub what we took off their website, and every screen knows it."""
from django.test import TestCase, override_settings

import website_adapter

from .. import put_back, ways_out
from ..changes import what_is_on
from ..models import WebsiteChange, WebsiteJob
from .support import KEY, change
from .test_leaving import _OnTheirWebsite

OURS = "a" * 40
BUTTON = "Reverts ada/site#9"
GIT = f'Revert "Remove 2 articles"\n\nThis reverts commit {OURS}.\n'


@override_settings(ROO_API_KEY=KEY)
class PutBack(_OnTheirWebsite, TestCase):
    def setUp(self):
        self.begin()

    def take_off(self, *articles, page=False, does="remove_all"):
        self.app.leave(does, *(articles if does == "remove_article" else ()))
        out = {**self.gone(*articles, page=page), "landed": {"pull_request": 9, "commit": OURS, "parent": "e" * 40, "at": "2026-12-23T05:00:00+00:00"}}
        waits = [change("setup", state="waiting", made=self.page["made"])] if page and does != "disconnect_take_out" else []
        self.turn("done", changes=[out, *waits], result=self.told(*articles, articles_page="gone" if page else "stays"))
        return out["id"]

    def hear(self, event, repository=42, **said):
        website_adapter.heard_from_github(event, {"repository": {"id": repository, "default_branch": "main"}, "installation": {"id": 123}, **said})

    def merged(self, body, *, base="main", merged=True, action="closed", **more):
        self.hear("pull_request", action=action, pull_request={"merged": merged, "body": body, "base": {"ref": base}}, **more)

    def on(self):
        return {row.article_id or row.kind for row in what_is_on(WebsiteChange.objects.all())}

    def state(self, row):
        return WebsiteChange.objects.get(pk=row).state

    def test_the_button_on_the_pull_request(self):
        """The articles are live again, with their page, and everything can be taken off once more."""
        off = self.take_off(self.one, self.two, page=True)
        self.assertEqual((self.on(), self.app.see(self.one)["state"], len(self.app.leaving()["ways"])), (set(), "ready", 1))
        self.assertEqual(self.app.leaving()["last"]["title"], "Your articles are off your website")
        self.merged(BUTTON)
        self.assertEqual((self.state(off), self.on()), ("taken_back", {str(self.one.pk), str(self.two.pk), "setup"}))
        self.assertFalse(WebsiteChange.objects.filter(kind="setup", state="waiting").exists(), "or the next article would bring a second articles page")
        self.assertEqual((self.app.see(self.one)["state"], self.app.leaving()["last"]), ("live", None))
        self.assertEqual([(way["does"], way["pages"]) for way in self.app.leaving()["ways"]], [("remove_all", 3), ("disconnect_keep", 0), ("disconnect_take_out", 3)])
        again = self.take_off(self.one, self.two, page=True)
        self.assertEqual((self.state(again), self.on()), ("live", set()))

    def test_by_hand(self):
        """``git revert`` names the commit, among whatever else they push with it. So does GitHub when their rules put everything into one commit."""
        off = self.take_off(self.one, does="remove_article")
        self.hear("push", ref="refs/heads/main", commits=[{"message": "New prices"}, {"message": GIT}, {"message": None}, "odd"])
        self.assertEqual((self.state(off), self.on()), ("taken_back", {str(self.one.pk), str(self.two.pk), "setup"}))
        self.assertEqual(self.app.see(self.one)["state"], "live")

    def test_they_set_their_branch_back(self):
        """``git reset`` and a forced push. Nothing says "revert" there, but their branch is where it was before ours."""
        off = self.take_off(self.one, does="remove_article")
        self.hear("push", ref="refs/heads/main", forced=True, before=OURS, after="f" * 40, commits=[{"message": "Remove the article, in other words"}])
        self.assertEqual(self.state(off), "live", "that may still be without it")
        self.hear("push", ref="refs/heads/main", forced=True, before=OURS, after="e" * 40, commits=[])
        self.assertEqual((self.state(off), self.app.see(self.one)["state"]), ("taken_back", "live"))

    def test_after_they_left(self):
        """Nothing is connected any more, and the screen still says what is so. Whoever connects again finds the articles on the list."""
        self.take_off(self.one, self.two, page=True, does="disconnect_take_out")
        self.assertTrue(self.app.leaving()["last"]["words"].startswith("All that MLAI had added is out of your code."))
        self.merged(BUTTON)
        last = self.app.leaving()["last"]
        self.assertTrue(last["words"].startswith("Taking out what MLAI had added was undone on GitHub, so it is in your code again. To take them out later, connect your website "
                                                 "again, or do it yourself."), last["words"])
        self.assertEqual((last["title"], last["buttons"][1]["does"]), ("Your website is disconnected", "by_hand"))

    def test_while_we_still_wait_for_the_live_page(self):
        """It would never change. So the job ends, the website stays connected, and the founder reads why."""
        self.app.leave("disconnect_take_out")
        out = {**self.gone(self.one, self.two, page=True), "landed": {"pull_request": 9, "commit": OURS}}
        self.turn("needs_founder", problem="press_publish_at_host", again_in=30, changes=[out], result={"merged": True}, saved={"leaving": {"removal": out["id"]}})
        self.assertEqual((self.app.leaving()["now"]["does"], self.on()), ("disconnect_take_out", set()))
        self.merged(BUTTON)
        seen = self.app.leaving()
        self.assertEqual((WebsiteJob.objects.get(kind="disconnect").state, seen["now"], len(seen["ways"]), self.on()), ("cancelled", None, 3, {str(self.one.pk), str(self.two.pk), "setup"}))
        self.assertEqual((seen["last"]["title"], seen["last"]["words"], seen["last"]["buttons"]), ("Your website isn't disconnected", ways_out.PUT_BACK, []))

    def test_while_a_worker_is_at_it(self):
        """It hears of it at once, and leaves."""
        self.app.leave("remove_all")
        out = {**self.gone(self.one, self.two, page=True), "landed": {"pull_request": 9, "commit": OURS}}
        job = self.worker.claim()
        self.worker.beat(job, changes=[out], saved={"leaving": {"removal": out["id"]}})
        self.merged(BUTTON)
        self.assertFalse(self.worker.beat(job).json()["go_on"])
        self.worker.finish(job, "cancelled")
        self.assertEqual((WebsiteJob.objects.get(kind="remove").state, self.app.leaving()["now"], self.on()), ("cancelled", None, {str(self.one.pk), str(self.two.pk), "setup"}))

    def test_what_undoes_nothing_of_ours(self):
        off = self.take_off(self.one, does="remove_article")
        self.merged(BUTTON, merged=False)
        self.merged(BUTTON, action="opened")
        self.merged(BUTTON, base="next")
        self.merged("Reverts ada/site#99\nReverts ada/site#8")
        self.merged("See ada/site#9, which reverts #9")
        self.merged(BUTTON, repository=43)
        self.hear("push", ref="refs/heads/next", commits=[{"message": GIT}])
        self.hear("push", ref="refs/heads/main", commits=[{"message": GIT.replace("a" * 40, "b" * 40)}, {"message": f"Remove 2 articles ({OURS})"}])
        self.hear("deployment_status", ref="refs/heads/main", commits=[{"message": GIT}])
        self.assertEqual((self.state(off), self.on()), ("live", {str(self.two.pk), "setup"}))

    def test_an_article_that_they_undid_stays_on_the_list(self):
        """It may be there in part. Here they can still take off what is left of it."""
        WebsiteChange.objects.filter(pk=self.rows[str(self.one.pk)]).update(landed={"pull_request": 9, "commit": OURS})
        self.merged(BUTTON)
        self.hear("push", ref="refs/heads/main", commits=[{"message": GIT}])
        self.assertIn(str(self.one.pk), self.on())

    def test_once_is_enough(self):
        self.take_off(self.one, self.two, page=True)
        self.assertEqual(put_back.heard_from_github("push", {"repository": {"id": 42}, "ref": "refs/heads/main", "commits": [{"message": GIT}]}), 1)
        self.assertEqual(put_back.heard_from_github("push", {"repository": {"id": 42}, "ref": "refs/heads/main", "commits": [{"message": GIT}]}), 0)

    def test_whatever_github_sends(self):
        for odd in (None, "text", [], {}, {"repository": 5}, {"repository": {"id": "42"}}, {"repository": {"id": True}}, {"repository": {"id": 42}, "pull_request": "x", "commits": "x"},
                    {"repository": {"id": 42}, "action": "closed", "pull_request": {"merged": True, "body": None, "base": None}},
                    {"repository": {"id": 42}, "action": "closed", "pull_request": {"merged": True, "body": BUTTON, "base": "main"}},
                    {"repository": {"id": 42}, "ref": 7, "commits": [None, {"message": 3}, {"message": GIT}]}):
            for event in ("pull_request", "push", "ping", ""):
                with self.subTest(event=event, odd=odd):
                    self.assertEqual(put_back.heard_from_github(event, odd), 0)

    def test_one_that_was_published_again_is_no_longer_off(self):
        self.take_off(self.one, does="remove_article")
        self.assertEqual(self.app.leaving()["last"]["title"], "Your article is off your website")
        self.record(self.live(self.one))
        self.assertIsNone(self.app.leaving()["last"])
        self.assertEqual(WebsiteJob.objects.filter(kind="remove").count(), 1)
