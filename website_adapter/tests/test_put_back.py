"""A founder undoes something of ours in their own code, and every screen knows it."""
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

import website_adapter
from content_factory.website_models import WebsiteConnection

from .. import publishing, put_back, queue, shown, tell, ways_out
from ..changes import what_is_on
from ..models import WebsiteChange, WebsiteJob
from .support import KEY, change, later, website
from .test_leaving import _OnTheirWebsite

OURS = "a" * 40
BUTTON = "Reverts ada/site#9"
GIT = f'Revert "Remove 2 articles"\n\nThis reverts commit {OURS}.\n'
LOVABLE = f"Reverted to commit {'d' * 40}"             # It names the version that they went back to.
MARK = "Published with MLAI Chat.\n\nMLAI-Change: 5f0c"


def files(*paths, before="old", after="new"):
    """As a change has them. ``None`` for the side where there is none."""
    return [{"path": path, "before": before and {"sha": before, "mode": "100644"}, "after": after and {"sha": after, "mode": "100644"}, "text": True} for path in paths]


class _OnGitHub(_OnTheirWebsite):
    def setUp(self):
        self.begin()

    def take_off(self, *articles, page=False, does="remove_all", **values):
        self.app.leave(does, *(articles if does == "remove_article" else ()))
        out = {**self.gone(*articles, page=page), "landed": {"pull_request": 9, "commit": OURS, "parent": "e" * 40, "at": "2026-12-23T05:00:00+00:00"}, **values}
        waits = [change("setup", state="waiting", made=self.page["made"])] if page and does != "disconnect_take_out" else []
        self.turn("done", changes=[out, *waits], result=self.told(*articles, articles_page="gone" if page else "stays"))
        return out["id"]

    def hear(self, event, repository=42, **said):
        website_adapter.heard_from_github(event, {"repository": {"id": repository, "default_branch": "main"}, "installation": {"id": 123}, **said})

    def merged(self, body, *, base="main", merged=True, action="closed", **more):
        self.hear("pull_request", action=action, pull_request={"merged": merged, "body": body, "base": {"ref": base}}, **more)

    def push(self, *commits, branch="main", after="f" * 40, **more):
        """Each commit names the files that came, changed and went."""
        self.hear("push", ref=f"refs/heads/{branch}", after=after, commits=[{"message": "Update", "added": [], "modified": [], "removed": [], **each} for each in commits], **more)

    def on(self):
        return {row.article_id or row.kind for row in what_is_on(WebsiteChange.objects.all())}

    def state(self, row):
        return WebsiteChange.objects.get(pk=row).state


@override_settings(ROO_API_KEY=KEY)
class PutBack(_OnGitHub, TestCase):
    """What GitHub's events say by themselves."""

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
        self.assertTrue(last["words"].startswith("Taking out what MLAI had added was undone, so it is in your code again. To take them out later, connect your website "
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

    def test_an_article_that_they_undid_stays_on_the_list_until_somebody_looked(self):
        """It may be there in part, and then they can still take off what is left of it."""
        WebsiteChange.objects.filter(pk=self.rows[str(self.one.pk)]).update(landed={"pull_request": 9, "commit": OURS})
        self.merged(BUTTON)
        self.push({"message": GIT, "removed": ["blog/one.webp"]})
        self.assertIn(str(self.one.pk), self.on())
        self.assertEqual(WebsiteJob.objects.get().request, {"look": True})

    def test_once_is_enough(self):
        self.take_off(self.one, self.two, page=True)
        self.assertEqual(put_back.heard_from_github("push", {"repository": {"id": 42}, "ref": "refs/heads/main", "commits": [{"message": GIT}]}), 1)
        self.assertEqual(put_back.heard_from_github("push", {"repository": {"id": 42}, "ref": "refs/heads/main", "commits": [{"message": GIT}]}), 0)

    def test_whatever_github_sends(self):
        for odd in (None, "text", [], {}, {"repository": 5}, {"repository": {"id": "42"}}, {"repository": {"id": True}}, {"repository": {"id": 42}, "pull_request": "x", "commits": "x"},
                    {"repository": {"id": 42}, "action": "closed", "pull_request": {"merged": True, "body": None, "base": None}},
                    {"repository": {"id": 42}, "action": "closed", "pull_request": {"merged": True, "body": BUTTON, "base": "main"}},
                    {"repository": {"id": 42}, "ref": 7, "commits": [None, {"message": 3}, {"message": GIT}]},
                    {"repository": {"id": 42}, "ref": "refs/heads/main", "forced": "yes", "commits": [{"added": "blog/one.webp", "removed": 7, "modified": [None, 3, ["blog/one.webp"]]}]}):
            for event in ("pull_request", "push", "ping", ""):
                with self.subTest(event=event, odd=odd):
                    self.assertEqual(put_back.heard_from_github(event, odd), 0)

    def test_one_that_was_published_again_is_no_longer_off(self):
        self.take_off(self.one, does="remove_article")
        self.assertEqual(self.app.leaving()["last"]["title"], "Your article is off your website")
        self.record(self.live(self.one))
        self.assertIsNone(self.app.leaving()["last"])
        self.assertEqual(WebsiteJob.objects.filter(kind="remove").count(), 1)


@override_settings(ROO_API_KEY=KEY)
class Looked(_OnGitHub, TestCase):
    """Somebody touched a file of ours, with whatever tool. What that means a worker sees in their code."""

    def looks(self):
        return [job for job in self.jobs("check") if queue.LOOK in job.about and job.state not in queue.ENDED]

    def look(self, *changes):
        """A worker looks, and says so while it is still at it."""
        job = self.worker.claim()
        self.assertEqual((job["kind"], job["request"]), ("check", {"look": True}))
        self.worker.beat(job, changes=list(changes))
        self.assertEqual(self.worker.finish(job, "done", result={"looked_at": "f" * 40}).status_code, 200)

    def test_an_article_that_went_with_an_earlier_version_is_not_live_any_more(self):
        """At Lovable, say. It can be published again, and nothing offers to take it off."""
        self.assertEqual(self.app.see(self.one)["state"], "live")
        self.push({"message": LOVABLE, "removed": ["blog/one.webp"], "modified": ["src/App.tsx"]})
        [job] = self.looks()
        self.assertEqual((job.about, job.asked_by, self.app.see(self.one)["state"]), (["look", "f" * 40], None, "live"))
        self.look({"id": self.rows[str(self.one.pk)], "state": "taken_back"})
        self.assertEqual((self.on(), self.app.see(self.one)["state"], self.app.leaving(self.one)["article"]), ({str(self.two.pk), "setup"}, "ready", None))
        self.assertEqual([(way["does"], way["pages"]) for way in self.app.leaving()["ways"]], [("remove_all", 2), ("disconnect_keep", 0), ("disconnect_take_out", 2)])

    def test_everything_came_back_with_an_earlier_version(self):
        """Every file that the removal had deleted. So the screens know it at once, and somebody looks all the same."""
        gone = {"files": [*files("blog/one.md", "blog/two.md", "blog/one.webp", after=None), *files("src/App.tsx")]}
        off = self.take_off(self.one, self.two, page=True, made=gone)
        self.push({"added": ["blog/one.md"]}, {"message": LOVABLE, "added": ["blog/two.md", "blog/one.webp"], "modified": ["src/App.tsx"]})
        self.assertEqual((self.state(off), self.on()), ("taken_back", {str(self.one.pk), str(self.two.pk), "setup"}))
        self.assertEqual((self.app.see(self.one)["state"], self.app.leaving()["last"], len(self.app.leaving()["ways"]), len(self.looks())), ("live", None, 3, 1))
        self.assertFalse(WebsiteChange.objects.filter(kind="setup", state="waiting").exists())

    def test_a_part_of_it_came_back(self):
        """Then the event doesn't say what is there, and the code does."""
        gone = {"files": files("blog/one.md", "blog/two.md", after=None)}
        off = self.take_off(self.one, self.two, page=True, made=gone)
        self.push({"message": LOVABLE, "added": ["blog/one.md"]})
        self.assertEqual((self.state(off), self.on(), self.app.leaving()["last"]["title"]), ("live", set(), "Your articles are off your website"))
        self.look({"id": off, "takes_out": [self.rows[str(self.two.pk)]]})
        self.assertEqual((self.on(), self.app.see(self.one)["state"], self.app.see(self.two)["state"]), ({str(self.one.pk), "setup"}, "live", "ready"))

    def test_one_file_alone_may_be_a_page_of_their_own(self):
        off = self.take_off(self.one, does="remove_article", made={"files": files("blog/one.md", after=None)})
        self.push({"added": ["blog/one.md"]})
        self.assertEqual((self.state(off), len(self.looks())), ("live", 1))

    def test_it_came_and_went_in_one_push(self):
        off = self.take_off(self.one, does="remove_article", made={"files": files("blog/one.md", "blog/one.webp", after=None)})
        both = ["blog/one.md", "blog/one.webp"]
        self.push({"message": LOVABLE, "added": both}, {"removed": both})
        self.assertEqual((self.state(off), len(self.looks())), ("live", 1))

    def test_after_they_left_nobody_opens_their_code(self):
        """The event alone says that everything is there again, and so does the screen."""
        gone = {"files": files("blog/one.md", "blog/two.md", after=None)}
        self.take_off(self.one, self.two, page=True, does="disconnect_take_out", made=gone)
        self.push({"message": LOVABLE, "added": ["blog/one.md"]})
        self.assertTrue(self.app.leaving()["last"]["words"].startswith("All that MLAI had added is out of your code."))
        self.push({"message": LOVABLE, "added": ["blog/one.md", "blog/two.md"]})
        last = self.app.leaving()["last"]
        self.assertTrue(last["words"].startswith("Taking out what MLAI had added was undone, so it is in your code again."), last["words"])
        self.assertEqual(([each["does"] for each in last["buttons"]][1:2], self.looks()), (["by_hand"], []))

    def test_an_article_without_a_file_of_its_own(self):
        """It is one entry in a list of theirs, so each change of that list counts."""
        WebsiteChange.objects.exclude(kind="setup").update(made={"addresses": ["/blog/one"], "files": files("src/posts.json")})
        self.push({"modified": ["src/prices.json"]})
        self.assertEqual(self.looks(), [])
        self.push({"modified": ["src/posts.json"]})
        self.assertEqual(len(self.looks()), 1)

    def test_who_has_no_need_of_it(self):
        """Their own work, what a worker put there itself, another branch, and a website that has nothing of ours."""
        ours = {"added": ["blog/one.webp"], "modified": ["blog/one.md"]}
        for said, more in (({"added": ["blog/three.md"], "modified": ["blog/one.md"], "removed": ["old.md"]}, {}), ({**ours, "message": f"Add article\n\n{MARK}"}, {}),
                           ({**ours, "message": "Put the website online again\n\nEvery file is as it was.\n\nMade with MLAI Chat."}, {}),
                           (ours, {"branch": "next"}), (ours, {"repository": 43}), ({**ours, "added": [], "message": GIT}, {})):
            with self.subTest(said=said, **more):
                self.push(said, **more)
                self.assertEqual(self.looks(), [])
        WebsiteChange.objects.update(state="waiting")
        self.push(ours, forced=True)
        self.assertEqual(self.looks(), [])

    def test_ours_and_theirs_in_one_push(self):
        """They merged ours by hand, and changed a file of ours in the same go."""
        self.push({"message": f"Add article\n\n{MARK}", "added": ["blog/one.webp"]}, {"removed": ["blog/one.webp"]})
        self.assertEqual(len(self.looks()), 1)

    def test_what_a_worker_takes_back_itself_is_not_undone_by_the_founder(self):
        """Their host could not build it without ours. The job that put it back says so when it is done."""
        out = {**self.gone(self.one, self.two, page=True), "made": {"files": files("blog/one.md", "blog/two.md", after=None)}, "landed": {"pull_request": 9, "commit": OURS}}
        self.app.leave("remove_all")
        job = self.worker.claim()
        self.worker.beat(job, changes=[out], saved={"leaving": {"removal": out["id"]}})
        self.push({"message": f"Put back: Remove 2 articles\n\n{MARK}", "added": ["blog/one.md", "blog/two.md"]})
        self.push({"message": f"Put back: Remove 2 articles\n\n{MARK}", "added": ["blog/one.md", "blog/two.md"]}, {"message": "Merge pull request #12", "added": ["blog/one.md", "blog/two.md"]})
        self.assertEqual((self.state(out["id"]), self.worker.beat(job).json()["go_on"]), ("live", True))

    def test_their_branch_was_set_to_something_else(self):
        self.push(forced=True)
        self.assertEqual(len(self.looks()), 1)

    def test_one_look_is_enough_until_somebody_begins(self):
        """What comes after that may have been missed, so somebody looks again."""
        for commit in "bcd":
            self.push({"removed": ["blog/one.webp"]}, after=commit * 40)
        self.assertEqual([job.about for job in self.looks()], [["look", "b" * 40]])
        job = self.worker.claim()
        self.push({"added": ["blog/one.webp"]}, after="e" * 40)
        self.push({"added": ["blog/one.webp"]}, after="e" * 40)
        self.assertEqual([each.about[1][0] for each in self.looks()], ["b", "e"])
        self.worker.finish(job, "done")
        self.look()
        self.assertEqual((self.looks(), self.worker.claim()), ([], None))

    def test_one_that_failed_has_another_go_with_the_next_push(self):
        """Whether it waits for our staff, for the founder, or only for a while."""
        self.push({"removed": ["blog/one.webp"]})
        for state, how in (("needs_us", {"problem": "our_machine"}), ("needs_founder", {"problem": "reconnect_github", "again_in": 3600}), ("again", {"words": "GitHub is down"})):
            with self.subTest(state):
                self.worker.finish(self.worker.claim(), state, **how)
                self.assertIsNone(self.worker.claim())
                self.push({"removed": ["blog/one.webp"]}, after="b" * 40)
                [job] = self.looks()
                self.assertEqual((job.state, job.problem, job.attempts, job.about), ("queued", "", 0, ["look", "f" * 40]))
        self.look()
        self.assertEqual(self.looks(), [])

    def test_whoever_leaves_needs_no_look(self):
        self.app.leave("disconnect_take_out")
        self.push({"removed": ["blog/one.webp"]})
        self.assertEqual((self.looks(), self.worker.claim()["kind"]), ([], "disconnect"))

    def test_where_our_access_ended(self):
        WebsiteConnection.objects.update(state="revoked")
        self.push({"removed": ["blog/one.webp"]})
        self.assertEqual(self.looks(), [])

    def test_another_startup_with_the_same_repository(self):
        other = website(repository_id=42, app_root="docs")
        self.push({"removed": ["blog/one.webp"]})
        self.assertEqual([job.connection_id for job in self.looks()], [self.website.pk])
        self.assertFalse(WebsiteJob.objects.filter(connection=other).exists())

    def test_it_costs_nothing_and_nobody_gets_a_letter(self):
        self.push({"removed": ["blog/one.webp"]})
        with patch.object(queue, "money_is_spent", return_value=True):
            job = self.worker.claim()
        self.assertEqual(job["request"], {"look": True})
        self.worker.finish(job, "needs_founder", problem="reconnect_github")
        with patch("content_factory.founder_transitions.notify_website_work") as letter:
            tell.sweep(timezone.now() + timedelta(minutes=5))
        letter.assert_not_called()
        self.assertEqual(self.app.see()["website"]["state"], "needs_you", "the screens say it")


@override_settings(ROO_API_KEY=KEY)
class ThereAgain(_OnGitHub, TestCase):
    """It is in their code again, and their host still has to build it. So nobody calls it live before a visitor finds it."""

    def setUp(self):
        super().setUp()
        self.presses(self.one, self.two)

    def hear(self, event, repository=42, **said):
        with self.captureOnCommitCallbacks(execute=True):
            super().hear(event, repository, **said)

    def turn(self, state, **answer):
        with self.captureOnCommitCallbacks(execute=True):
            return super().turn(state, **answer)

    def look(self, *changes):
        """A worker sees in their code what is there."""
        job = self.worker.claim("check")
        with self.captureOnCommitCallbacks(execute=True):
            self.worker.beat(job, changes=list(changes))
        self.worker.finish(job, "done")

    def goes_and_comes(self, article):
        """They go back to an earlier version of their website, and forward again."""
        for files, how in (({"removed": ["blog/one.webp"]}, {"state": "taken_back"}), ({"added": ["blog/one.webp"]}, {"state": "live", "landed": {"seen_live_at": ""}})):
            self.push({"message": LOVABLE, **files})
            self.look({"id": self.rows[str(article.pk)], **how})

    def waits(self):
        return [job for job in self.jobs() if queue.THERE_AGAIN in job.about and job.state not in queue.ENDED]

    def shows(self, article, *expected):
        now = self.app.see(article)
        self.assertEqual((now["state"], now["words"], now["button"]["text"]), expected)

    def seen(self, *names):
        return [{"id": name, "landed": {"seen_live_at": "2026-12-24T12:40:00+00:00"}} for name in names]

    def letters(self):
        with patch("content_factory.founder_transitions.notify_website_work") as letter:
            tell.sweep(timezone.now() + timedelta(minutes=5))
        return letter.call_args_list

    def test_a_removal_that_they_undid(self):
        self.take_off(self.one, self.two, page=True)
        self.letters()
        self.merged(BUTTON)
        self.push({"message": GIT, "added": ["blog/one.webp"]})
        self.assertEqual(len(self.waits()), 1, "however often GitHub says it")
        for each in (self.one, self.two):
            self.shows(each, "publishing", shown._BACK, "Going live…")
        self.assertEqual(self.app.see()["articlesPage"]["state"], "publishing")
        job = self.worker.claim()
        self.assertEqual((job["kind"], job["request"]["there_again"], job["request"]["setup"], sorted(each["title"] for each in job["request"]["articles"])),
                         ("publish", True, self.page["id"], ["How to hire", "How to pitch"]))
        there = [row for row in job["changes"] if row["state"] == "live"]
        self.assertEqual([row["landed"]["seen_live_at"] for row in there], [""] * 3)
        self.worker.finish(job, "later", again_in=15)
        self.shows(self.one, "publishing", shown._BACK, "Going live…")
        later(seconds=15)
        self.turn("done", changes=self.seen(*(row["id"] for row in there)), result={"opened": True})
        self.shows(self.one, "live", "", "View article")
        self.assertEqual((self.app.see()["articlesPage"]["state"], self.letters()), ("live", []), "they did it themselves, and read it here")

    def test_one_that_a_worker_finds(self):
        """Nothing in the event says that it is there again."""
        self.goes_and_comes(self.one)
        self.shows(self.one, "publishing", shown._BACK, "Going live…")
        self.shows(self.two, "live", "", "View article")
        [job] = self.waits()
        self.assertEqual((job.about[1:], job.request["setup"]), ([f"{self.one.pk}:v1"], ""))
        self.turn("done", changes=self.seen(self.rows[str(self.one.pk)]))
        self.shows(self.one, "live", "", "View article")

    def test_where_they_press_publish_themselves(self):
        self.goes_and_comes(self.one)
        self.letters()
        self.turn("needs_founder", problem="press_publish_at_host", again_in=30)
        now = self.app.see(self.one)
        self.assertEqual((now["state"], now["words"]), ("needs_you", "It is in your code. Vercel shows it to visitors once you press Publish there."))
        self.assertEqual(self.letters(), [], "they may go back and forward all day")
        later(minutes=1)
        self.turn("cancelled", result={"taken_out": "https://github.com/ada/site/pull/1"}, changes=[{"id": self.rows[str(self.one.pk)], "state": "taken_back"}])
        self.shows(self.one, "ready", shown.ENDED["taken_out"], "Publish")
        self.assertEqual(self.letters(), [])

    def test_when_nobody_can_tell(self):
        """Their website keeps us out by now. It counts as live, the screen says what we know, and nobody looks again."""
        self.goes_and_comes(self.one)
        self.turn("done", result={"opened": False}, changes=[{"id": self.rows[str(self.one.pk)], "landed": {"seen_live_at": None}}])
        self.shows(self.one, "live", "It is in your website's code. We couldn't check it on your website.", "View article")
        self.presses(self.written.write("How to sell"))
        self.assertEqual(self.waits(), [])

    def test_a_removal_that_finds_itself_undone(self):
        """The event didn't tell. While the removal still waited for the page to be gone, it looked in their code."""
        self.app.leave("remove_article", self.one)
        removal, article = self.gone(self.one), self.rows[str(self.one.pk)]
        self.turn("later", again_in=15, changes=[removal])
        later(seconds=15)
        job = self.worker.claim("remove")
        with self.captureOnCommitCallbacks(execute=True):
            self.worker.beat(job, changes=[{"id": removal["id"], "state": "taken_back"}, {"id": article, "state": "live", "landed": {"seen_live_at": ""}}])
            self.worker.finish(job, "cancelled", result={"undone_on_github": True})
        self.assertEqual([job.about[1:] for job in self.waits()], [[f"{self.one.pk}:v1"]])
        self.shows(self.one, "publishing", shown._BACK, "Going live…")

    def test_a_version_from_before_their_last_change(self):
        self.one.version = "v2"
        self.goes_and_comes(self.one)
        self.shows(self.one, "changed", shown._EARLIER, "Publish changes")
        self.assertEqual(self.waits()[0].about[1:], [f"{self.one.pk}:v1"])

    def test_what_is_on_its_way_already_is_waited_for_once(self):
        """They pressed Publish and had it back themselves before a worker began, or after that."""
        self.push({"message": LOVABLE, "removed": ["blog/one.webp"]})
        self.look({"id": self.rows[str(self.one.pk)], "state": "taken_back"})
        self.assertEqual(self.app.press(self.one).status_code, 202)
        job = self.worker.claim("publish")
        with self.captureOnCommitCallbacks(execute=True):
            self.worker.beat(job, changes=[{"id": self.rows[str(self.one.pk)], "state": "live", "landed": {"seen_live_at": ""}}])
        self.assertEqual((self.waits(), self.app.see(self.one)["state"]), ([], "publishing"))

    def test_what_somebody_presses_for_does_not_wait_for_it(self):
        """Their host may take its time, and at Lovable nothing happens before they are back there."""
        three = self.written.write("How to sell")
        self.goes_and_comes(self.one)
        self.turn("later", again_in=60)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.app.press(three).status_code, 202)
        self.assertEqual(self.app.see(three)["button"]["text"], "Starting…")
        job = self.worker.claim("publish")
        self.assertEqual([each["title"] for each in job["request"]["articles"]], ["How to sell"])
        self.worker.finish(job, "later", again_in=600)
        later(minutes=1)
        self.assertIn("there_again", self.worker.claim("publish")["request"], "and it doesn't wait for them")

    def gives_way_to(self, press):
        """Somebody presses for one of the articles that a worker waits for. That goes first, and the others are still waited for."""
        self.take_off(self.one, self.two, page=True)
        self.merged(BUTTON)
        self.turn("later", again_in=60)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(press().status_code, 202)
        [job] = self.waits()
        self.assertEqual((job.about[1:], [each["title"] for each in job.request["articles"]], job.request["setup"]),
                         ([f"{self.two.pk}:v1", f"setup:{self.page['id']}"], ["How to hire"], self.page["id"]))
        return self.worker.claim()

    def test_a_press_on_a_newer_version_counts(self):
        job = self.gives_way_to(self.edit)
        self.assertEqual((job["kind"], job["request"]["articles"][0]["version"], "there_again" in job["request"]), ("publish", "v2", False))

    def test_a_press_to_take_it_off_counts(self):
        job = self.gives_way_to(lambda: self.app.leave("remove_article", self.one))
        self.assertEqual((job["kind"], [each["article_id"] for each in job["request"]["articles"]]), ("remove", [str(self.one.pk)]))

    def edit(self):
        self.one.version = "v2"
        return self.app.press(self.one)

    def test_one_that_is_gone_once_more_does_not_go_in_with_a_press_on_another(self):
        """They took both out again, and pressed before a worker saw that. A press brings what it was for."""
        self.take_off(self.one, self.two, page=True)
        self.merged(BUTTON)
        self.turn("later", again_in=60)
        WebsiteChange.objects.filter(pk__in=self.rows.values()).update(state=WebsiteChange.TAKEN_BACK)
        self.assertEqual(self.edit().status_code, 202)
        press = next(job for job in self.jobs("publish") if job.state == "queued" and queue.THERE_AGAIN not in job.about)
        self.assertEqual([each["title"] for each in press.request["articles"]], ["How to pitch"])

    def test_many_at_once(self):
        self.take_off(self.one, self.two, page=True)
        with patch.object(publishing, "_MOST_AT_ONCE", 1):
            self.merged(BUTTON)
        self.assertEqual([(len(job.about), len(job.request["articles"]), job.request["setup"]) for job in self.waits()], [(3, 1, self.page["id"]), (2, 1, "")])

    def test_after_they_came_back_to_us(self):
        """They disconnected, kept their articles and connected the same code again. Then what went in did so through another connection."""
        before = WebsiteConnection.objects.create(organization=self.website.organization, github_repo=self.website.github_repo, state="disconnected")
        WebsiteJob.objects.filter(connection=self.website).update(connection=before)
        self.goes_and_comes(self.one)
        self.assertEqual([each["title"] for each in self.waits()[0].request["articles"]], ["How to pitch"])

    def test_after_they_left_nobody_waits(self):
        self.take_off(self.one, self.two, page=True, does="disconnect_take_out")
        self.merged(BUTTON)
        self.assertEqual((self.waits(), WebsiteChange.objects.filter(landed__seen_live_at="").count()), ([], 0))

    def test_while_they_leave_nobody_waits(self):
        self.push({"message": LOVABLE, "removed": ["blog/one.webp"]})
        self.look({"id": self.rows[str(self.one.pk)], "state": "taken_back"})
        self.push({"message": LOVABLE, "added": ["blog/one.webp"]})
        look = self.worker.claim("check")
        self.assertEqual(self.app.leave("disconnect_take_out").status_code, 202)
        with self.captureOnCommitCallbacks(execute=True):
            self.worker.beat(look, changes=[{"id": self.rows[str(self.one.pk)], "state": "live", "landed": {"seen_live_at": ""}}])
        self.assertEqual(self.waits(), [])

    def test_a_fault_of_ours_changes_nothing_else(self):
        off = self.take_off(self.one, does="remove_article")
        with patch.object(publishing.Website, "packages_on", side_effect=RuntimeError), self.assertLogs("website_adapter.publishing", "ERROR"):
            self.push({"message": GIT, "added": ["blog/one.webp"]})
        self.assertEqual((self.state(off), self.app.see(self.one)["state"], len(self.jobs("check"))), ("taken_back", "live", 1))
