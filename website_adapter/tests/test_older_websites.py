"""A website that was connected before there was this app: its owner takes articles off and leaves with the same presses."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from django.test import TestCase, override_settings
from django.utils import timezone

from content_factory.models import OrganizationContentConfig, WrittenArticle
from content_factory.website_connections import contract_for, transition_connection
from content_factory.website_contract import WebsiteAuthorityError, validate_authority
from content_factory.website_lifecycle import project_owner
from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation, WebsiteConnectionTarget, WebsiteRepositoryMutation
from content_factory.website_removal_manifest import archive_records, current_articles
from founder_tools.models import VibeRaisingCompany
from workflow_runs.models import ContentFactoryRun

import website_adapter

from .. import leaving, older, queue, tell
from ..ending import follow
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import KEY, App, GitHub, Worker, change, founder, later, website

CHECK, CONNECT, DISCONNECT, REMOVE = WebsiteJob.CHECK, WebsiteJob.CONNECT, WebsiteJob.DISCONNECT, WebsiteJob.REMOVE


class _Older(TestCase):
    """A founder whose website the older code looks after. Two articles are on it, and one is still a draft."""

    def setUp(self):
        self.worker, self.founder = Worker(), founder()
        self.website = website(self.founder)
        WebsiteSetup.objects.all().delete()
        self.company = VibeRaisingCompany.objects.get(organization=self.website.organization)
        self.app = App(self.founder, self.company)
        self.pitch, self.hire = self.wrote("How to pitch", 11, path="/articles/how-to-pitch"), self.wrote("How to hire", 12, url="https://www.example.test/articles/how-to-hire")
        self.draft = self.wrote("How to sell")
        WebsiteConnectionTarget.objects.create(connection=self.website, target_key="articles", generation=1, contract={"route_path": "/articles"})
        for number in (7, 11):
            self.changed(number)

    def wrote(self, title, number=0, *, path="", url="", repository="ada/site"):
        return WrittenArticle.objects.create(
            organization=self.website.organization, title=title, slug=title.lower().replace(" ", "-"), category="guides", primary_keyword=title,
            canonical_path=path, live_url=url or None, pr_url=f"https://github.com/{repository}/pull/{number}" if number else None, pr_number=number or None,
            publish_status="live" if number else "written", published_at=timezone.now().replace(year=2026, month=12, day=1), source_run_id=f"run-{title[-5:]}")

    def changed(self, number, connection=None, repository="ada/site"):
        WebsiteRepositoryMutation.objects.create(connection=connection or self.website, generation=1, operation_id=str(uuid.uuid4()), run_id=f"publish-{number}", base_sha="b", patch_digest="d",
                                                 pr_url=f"https://github.com/{repository}/pull/{number}")

    def found(self, *articles, page=True, gone=()):
        """What a worker finds in the history of their code. ``gone``: the founder deleted these themselves."""
        def side(sha):
            return {"sha": sha, "mode": "100644"}

        def row(kind, number, address, article_id="", path="app/articles/page.tsx"):
            return change(kind, id=str(uuid.uuid5(self.website.pk, f"pull request {number}")), article_id=article_id, article_version=f"pull-request-{number}" if article_id else "", state="live",
                          imported=True, landed={"at": "2026-12-01T00:00:00+00:00", "pull_request": number}, made={
                              "base_commit": "c0", "addresses": [address] if address else [], "files": [{"path": path, "before": None, "after": side(f"s{number}"), "text": True}]})

        return [*([row("setup", 7, "/articles")] if page else []), *(row("article", article.pr_number, "" if article in gone else f"/articles/{article.slug}", str(article.pk), f"content/{article.slug}.md")
                                                                    for article in articles)]

    def looked(self, *rows):
        """Their screen was opened and a worker looked."""
        self.app.leaving()
        job = self.worker.claim()
        self.assertEqual((job["kind"], [each.about for each in WebsiteJob.objects.filter(pk=job["id"])]), ("check", [["look_back"]]))
        self.worker.beat(job, changes=list(rows or self.found(self.pitch, self.hire)))
        self.assertEqual(self.worker.finish(job, "done", result={"looked_at": "tip", "added": len(rows)}).status_code, 200)
        return job

    def turn(self, state, **answer):
        job = self.worker.claim()
        self.assertEqual(self.worker.finish(job, state, **answer).status_code, 200)
        return job

    def gone(self, *numbers):
        return change("removal", article_id="", state="live", takes_out=[str(uuid.uuid5(self.website.pk, f"pull request {number}")) for number in numbers])

    def told(self, *articles, **more):
        return {"removed": [{"article_id": str(article.pk), "title": article.title, "link": ""} for article in articles], "articles_page": "stays", "pull_request": "https://github.com/ada/site/pull/99", **more}

    def ways(self, article=None):
        return {way["does"]: way for way in self.app.leaving(article)["ways"]}

    def connection(self):
        return WebsiteConnection.objects.get(pk=self.website.pk)


@override_settings(ROO_API_KEY=KEY, WEBSITE_ADAPTER_NEW_CONNECTIONS="on")
class Looking(_Older):
    """Before anybody can say how many pages would stop working."""

    def test_opening_the_screen_has_a_worker_look(self):
        seen = self.app.leaving()
        self.assertEqual((seen["here"], seen["now"]["title"], seen["now"]["state"], seen["now"]["buttons"][0]["busy"]), (True, "Finding what MLAI added to your website", "looking", True))
        self.assertEqual(([(way["does"], way["pages"]) for way in seen["ways"]], seen["pollAfterMs"]), ([("disconnect_keep", 0)], 3000), "whoever keeps the articles never has to wait")
        self.assertEqual(self.app.leave("disconnect_take_out", pages=0).json()["detail"], "We are still finding what MLAI added to your website. Look again in a minute.")
        self.assertEqual((WebsiteJob.objects.count(), self.app.leaving(self.pitch)["article"]), (1, None))
        job = self.worker.claim()
        self.worker.beat(job, step="Finding everything that MLAI added")
        self.assertEqual(self.app.leaving()["now"]["buttons"][0]["step"], "Finding everything that MLAI added")
        self.worker.finish(job, "done", changes=self.found(self.pitch, self.hire))
        seen = self.app.leaving()
        self.assertEqual(([way["does"] for way in seen["ways"]], seen["now"], seen["pollAfterMs"]), (["remove_all", "disconnect_keep", "disconnect_take_out"], None, 60000))
        self.assertIsNone(self.worker.claim(), "it was only just looked at")

    def test_what_the_worker_starts_from(self):
        moved = WebsiteConnection.objects.create(organization=self.website.organization, repository_id=42, github_repo="ada/old-name", state="disconnected")
        self.changed(3, moved, "ada/old-name")
        another = WebsiteConnection.objects.create(organization=self.website.organization, repository_id=77, github_repo="ada/shop", state="disconnected")
        self.changed(5, another, "ada/shop")
        self.wrote("How to price", 5, repository="ada/shop")
        first = self.wrote("How to begin", 3, repository="ada/old-name", url="https://github.com/ada/old-name/blob/main/a.md")
        job = self.looked()
        known = job["request"]["look_back"]
        self.assertEqual((job["setup"], known["website"], known["articles_at"], known["pull_requests"]), (None, str(self.website.pk), "/articles", [3, 7, 11, 12]))
        self.assertEqual({each["article_id"]: (each["title"], each["slug"], each["address"], each["date"], each["pull_requests"]) for each in known["articles"]}, {
            str(self.pitch.pk): ("How to pitch", "how-to-pitch", "/articles/how-to-pitch", "2026-12-01", [11]), str(self.hire.pk): ("How to hire", "how-to-hire", "/articles/how-to-hire", "2026-12-01", [12]),
            str(self.draft.pk): ("How to sell", "how-to-sell", "", "2026-12-01", []), str(first.pk): ("How to begin", "how-to-begin", "", "2026-12-01", [3])},
            "the address of an article counts only when it is on their own website")

    def test_where_the_articles_are_when_nobody_wrote_it_down(self):
        WebsiteConnectionTarget.objects.all().delete()
        self.assertEqual(self.looked()["request"]["look_back"]["articles_at"], "/articles")
        OrganizationContentConfig.objects.update(article_system={"routePath": "/blog"})
        self.assertEqual(older._articles_at([self.website], []), "/blog")

    def test_it_is_looked_at_again_after_a_while(self):
        self.looked()
        WebsiteJob.objects.update(ended_at=timezone.now() - timedelta(minutes=20))
        self.assertEqual((len(self.ways()), self.app.leaving()["now"]), (3, None), "what was seen a moment ago still counts")
        self.assertEqual(self.worker.claim()["request"]["look_back"]["website"], str(self.website.pk))
        WebsiteJob.objects.filter(state="done").update(ended_at=timezone.now() - timedelta(minutes=70))
        self.assertEqual((list(self.ways()), self.app.leaving()["now"]["state"]), (["disconnect_keep"], "looking"))

    def test_when_nobody_can_look(self):
        self.app.leaving()
        self.turn("needs_founder", problem="reconnect_github", again_in=3600)
        seen = self.app.leaving()
        self.assertEqual((seen["now"]["state"], [each["does"] for each in seen["now"]["buttons"]], [way["does"] for way in seen["ways"]], seen["pollAfterMs"]),
                         ("needs_you", ["reconnect_github"], ["disconnect_keep"], 20000))
        self.assertIn("so we can't take anything out of it", seen["now"]["words"])
        with override_settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True), patch("content_factory.founder_transitions.notify_website_work") as letter:
            tell.sweep()
        letter.assert_not_called()
        WebsiteJob.objects.update(state="needs_us", problem="our_machine", not_before=None)
        self.assertEqual((self.app.leaving()["now"]["state"], self.worker.claim()), ("on_us", None))
        WebsiteJob.objects.update(updated_at=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self.app.leaving()["now"]["state"], "looking", "whoever comes back later gets another go")
        self.assertIsNotNone(self.worker.claim())

    def test_it_costs_nothing_so_money_does_not_hold_it_up(self):
        another = website(founder(), repository_id=43)
        queue.ask(another, CHECK, about=["another:v1"])
        self.app.leaving()
        with patch.object(queue, "money_is_spent", return_value=True):
            self.assertIn("look_back", self.worker.claim()["request"])
            self.assertIsNone(self.worker.claim())

    def test_only_for_whom_it_is_open(self):
        for who, here in (("off", False), ("staff", False), ("on", True)):
            with self.subTest(who), override_settings(WEBSITE_ADAPTER_NEW_CONNECTIONS=who):
                self.assertEqual((self.app.leaving()["here"], WebsiteJob.objects.exists()), (here, here))
        self.looked()
        self.app.leave("remove_all")
        with override_settings(WEBSITE_ADAPTER_NEW_CONNECTIONS="off"):
            self.assertEqual((self.app.leaving()["here"], self.app.leaving()["now"]["does"]), (True, "remove_all"), "one that is on its way is seen to its end")
            self.turn("done", changes=[self.gone(11, 12)], result=self.told(self.pitch, self.hire))
            seen = self.app.leaving()
            self.assertEqual((seen["here"], seen["ways"], self.app.leave("disconnect_keep", pages=0).status_code), (False, [], 409))

    def test_what_began_in_the_older_code_ends_there(self):
        removal = WebsiteConnectionOperation.objects.create(connection=self.website, generation=1, idempotency_key="removal", action="remove-articles", state="awaiting_merge")
        self.assertFalse(self.app.leaving()["here"])
        removal.delete()
        self.assertTrue(self.app.leaving()["here"])
        self.turn("done", result={"looked_at": "tip", "added": 0})
        transition_connection(OrganizationContentConfig.objects.get(), action="disconnect", expected=contract_for(self.website))
        WebsiteJob.objects.update(ended_at=timezone.now() - timedelta(days=1))
        self.assertEqual((self.app.leaving()["here"], self.app.leaving()["now"], WebsiteJob.objects.count()), (False, None, 1), "nobody looks at a website that isn't connected")

    def test_a_website_that_is_connected_anew_is_looked_back_at_too(self):
        queue.ask(self.website, CONNECT)
        self.assertEqual(self.worker.claim()["request"]["look_back"]["pull_requests"], [7, 11, 12])

    def test_a_setup_that_never_finished_is_looked_for_although_nobody_wrote_it_down(self):
        """It may have been merged all the same, and then our articles page would count as the founder's."""
        new = website(founder(), repository_id=43, ready=False)
        queue.ask(new, CONNECT)
        job = self.worker.claim()
        known = job["request"]["look_back"]
        self.assertEqual((known["website"], known["articles"], known["pull_requests"]), (str(new.pk), [], []))
        self.worker.finish(job, "done")
        for kind in (WebsiteJob.PUBLISH, WebsiteJob.REMOVE, WebsiteJob.DISCONNECT):
            with self.subTest(kind):
                queue.ask(new, kind)
                job = self.worker.claim()
                self.assertEqual((job["kind"], "look_back" in job["request"]), (kind, False), "what we did since is on the list")
                self.worker.finish(job, "cancelled")


@override_settings(ROO_API_KEY=KEY, WEBSITE_ADAPTER_NEW_CONNECTIONS="on")
class WaysOut(_Older):
    """The four presses."""

    def test_what_the_founder_reads(self):
        self.looked(*self.found(self.pitch, self.hire, self.draft, gone=[self.draft]))
        ways = self.ways()
        self.assertEqual({does: way["pages"] for does, way in ways.items()}, {"remove_all": 2, "disconnect_keep": 0, "disconnect_take_out": 3}, "one that they deleted themselves is no page")
        self.assertEqual(ways["remove_all"]["words"], "2 pages will stop working: the 2 articles from MLAI. Your website stays connected, and you still have your articles here. "
                                                      "Your articles page stays too.")
        self.assertEqual(ways["disconnect_keep"]["words"], "No page stops working: 2 articles and your articles page stay on your website, in your own code. MLAI can't change them any more. "
                                                           "Pictures in older articles still come from MLAI, and keep working.")
        self.assertTrue(ways["disconnect_take_out"]["words"].startswith("3 pages will stop working: 2 articles and your articles page. All that MLAI added to your code goes"))
        self.assertEqual(ways["disconnect_take_out"]["list"], [{"title": "How to pitch", "link": "https://example.test/articles/how-to-pitch"},
                                                               {"title": "How to hire", "link": "https://example.test/articles/how-to-hire"}, {"title": "Your articles page", "link": "https://example.test/articles"}])

    def test_one_article(self):
        self.looked(*self.found(self.pitch))
        self.assertEqual(self.app.leaving(self.pitch)["article"]["words"], "1 page will stop working: this article. Everything else on your website stays as it is.", "also when it is the last one")
        self.assertIsNone(self.app.leaving(self.hire)["article"])
        self.app.leave("remove_article", self.pitch)
        job = self.turn("done", changes=[self.gone(11)], result=self.told(self.pitch))
        self.assertEqual((job["request"]["articles"], job["request"]["look_back"]["website"]), ([{"article_id": str(self.pitch.pk), "title": "How to pitch", "date": "2026-12-01"}], str(self.website.pk)))
        self.assertIsNone(self.app.leaving(self.pitch)["article"])
        self.assertEqual({does: way["pages"] for does, way in self.ways().items()}, {"disconnect_keep": 0, "disconnect_take_out": 1}, "only the articles page is left")

    def test_the_older_lists_know_what_is_off(self):
        self.looked()
        self.app.leave("remove_article", self.hire)
        self.turn("done", changes=[self.gone(12)], result=self.told(self.hire))
        self.assertEqual(set(current_articles(self.website.organization)), {self.pitch, self.draft})
        [off] = archive_records(self.website.organization).values()
        self.assertEqual((off["id"], off["title"], off["url"], off["sourceRunId"], off["run_id"]), (str(self.hire.pk), "How to hire", f"https://{self.website.organization.domain}/articles/how-to-hire", "run- hire", "run- hire"))
        self.app.leave("remove_all")
        self.turn("done", changes=[self.gone(11)], result=self.told(self.pitch))
        self.assertEqual({each["run_id"] for each in archive_records(self.website.organization).values()}, {"run- hire", "publish-11"})
        self.assertEqual((WebsiteConnectionOperation.objects.filter(action="remove-articles").count(), self.connection().state), (2, "connected"))

    def test_the_older_lists_know_what_somebody_put_back_on_github(self):
        self.looked()
        for number, article in ((12, self.hire), (11, self.pitch)):
            self.app.leave("remove_article", article)
            self.turn("done", changes=[{**self.gone(number), "landed": {"pull_request": 90 + number, "commit": "c" * 40}}], result=self.told(article))
        self.assertEqual((set(current_articles(self.website.organization)), self.app.leaving(self.hire)["article"]), ({self.draft}, None))
        website_adapter.heard_from_github("pull_request", {"action": "closed", "repository": {"id": 42}, "pull_request": {
            "merged": True, "body": "Reverts ada/site#102", "base": {"ref": "main"}}})
        self.assertEqual((set(current_articles(self.website.organization)), set(archive_records(self.website.organization))), ({self.hire, self.draft}, {str(self.pitch.pk)}))
        self.assertEqual((self.app.leaving(self.hire)["article"]["pages"], self.app.leaving(self.pitch)["article"]), (1, None))
        self.assertEqual({row.state: row.receipt["message"] for row in WebsiteConnectionOperation.objects.filter(action="remove-articles")}, {
            "completed": "Taken off your website.", "cancelled": "It is on your website again."})

    def test_the_older_lists_know_what_somebody_deleted_themselves(self):
        """A website that this app looks after since it was connected anew. For an older one the next look back is soon enough: opening the screen asks for it."""
        def look(state="", *articles):
            website_adapter.heard_from_github("push", {"repository": {"id": 42}, "ref": "refs/heads/main", "after": "f" * 40, "commits": [{"removed": ["content/how-to-pitch.md"]}]})
            if not articles:
                return self.assertIsNone(self.worker.claim())
            self.turn("done", changes=[{"id": str(uuid.uuid5(self.website.pk, f"pull request {article.pr_number}")), "state": state} for article in articles])

        self.looked()
        look()
        WebsiteSetup.objects.create(connection=self.website)
        look("taken_back", self.pitch, self.hire)
        self.assertEqual((set(current_articles(self.website.organization)), set(archive_records(self.website.organization))), ({self.draft}, {str(self.pitch.pk), str(self.hire.pk)}))
        look("live", self.pitch)
        self.assertEqual((set(current_articles(self.website.organization)), set(archive_records(self.website.organization))), ({self.pitch, self.draft}, {str(self.hire.pk)}))
        look("live", self.hire)
        self.assertEqual((set(current_articles(self.website.organization)), archive_records(self.website.organization)), ({self.pitch, self.hire, self.draft}, {}))
        self.assertEqual([row.state for row in WebsiteConnectionOperation.objects.filter(action="remove-articles")], ["cancelled", "cancelled"])

    def test_taking_everything_out_ends_what_the_older_code_has_going(self):
        run = ContentFactoryRun.objects.create(run_id="run-1", organization=self.website.organization, workflow="article_generation", status="running", github_repo="ada/site",
                                               run_request={"website_connection_id": str(self.website.pk), "connection_generation": 1})
        self.looked()
        self.app.leave("disconnect_take_out")
        job = self.turn("done", changes=[self.gone(7, 11, 12)], result=self.told(self.pitch, self.hire, articles_page="gone"))
        self.assertEqual((job["request"]["keep_articles"], job["request"]["look_back"]["articles_at"]), (False, "/articles"))
        run.refresh_from_db()
        self.assertEqual((self.connection().state, run.status, list(current_articles(self.website.organization))), ("disconnected", "cancelled", [self.draft]))
        self.assertFalse(website_adapter.on_new_path(self.website), "it never becomes one of ours")
        seen = self.app.leaving()
        self.assertEqual((seen["ways"], seen["now"], seen["last"]["title"]), ([], None, "Your website is disconnected"))
        self.assertTrue(seen["last"]["words"].startswith("All that MLAI had added is out of your code."))
        WebsiteJob.objects.update(ended_at=timezone.now() - timedelta(days=30))
        self.assertEqual((self.app.leaving(), self.worker.claim()), (seen, None), "for as long as it is so, and nobody looks again")

    def test_whoever_keeps_the_articles_needs_nobody_of_ours(self):
        self.app.leaving()
        self.app.leave("disconnect_keep")
        self.assertEqual({job.kind: job.state for job in WebsiteJob.objects.all()}, {"check": "cancelled", "disconnect": "queued"})
        WebsiteJob.objects.filter(kind=DISCONNECT).update(created_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual((leaving.sweep()["ended"], self.connection().state), (1, "disconnected"))
        self.assertEqual(self.app.leaving()["last"]["words"].partition(".")[0], "Nothing changed on example")
        self.assertEqual(set(current_articles(self.website.organization)), {self.pitch, self.hire, self.draft})

    def test_only_what_is_still_there_is_kept(self):
        self.looked(*self.found(self.pitch, self.hire, self.draft, gone=[self.draft]))
        self.app.leave("disconnect_keep")
        WebsiteJob.objects.filter(kind=DISCONNECT).update(created_at=timezone.now() - timedelta(minutes=11))
        leaving.sweep()
        self.assertTrue(self.app.leaving()["last"]["words"].startswith("Your 2 articles stay on example.test, in your own code. To take them out later, connect"))

    def test_without_us_when_our_access_is_gone(self):
        self.looked()
        self.app.leave("disconnect_take_out")
        self.turn("needs_founder", problem="reconnect_github", again_in=3600)
        self.assertIn("by_hand", [each["does"] for each in self.app.leaving()["now"]["buttons"]])
        said = self.app.http.get("/api/v1/my-startup/leaving/by-hand", {"company_id": str(self.company.pk)}).json()["text"]
        self.assertIn("This takes out 2 articles and your articles page.", said)
        self.assertIn("- `content/how-to-hire.md`", said)

    def test_the_host_by_its_name(self):
        self.looked()
        self.app.leave("remove_all")
        self.turn("needs_founder", problem="press_publish_at_host", again_in=3600, link="https://lovable.dev/projects/1", result={"merged": "c9"},
                  saved={"setup": {"facts": {"host": "lovable"}}}, changes=[self.gone(11, 12)])
        self.assertIn("Lovable shows your website without it once you press Publish there.", self.app.leaving()["now"]["words"])
        self.assertEqual(tell._host(WebsiteJob.objects.get(kind=REMOVE)), "lovable")

    def test_a_note_can_open_a_page(self):
        self.looked()
        self.app.leave("remove_all")
        delete = "https://github.com/ada/site/delete/main/.github/workflows/check.yml"
        self.turn("done", changes=[self.gone(11, 12)], result=self.told(self.pitch, self.hire, by_hand=[{"path": ".github/workflows/check.yml", "words": "Please delete the file.", "link": delete}]))
        [note] = self.app.leaving()["last"]["notes"]
        self.assertEqual((note["title"], note["items"][0]["link"]), ("Good to know", delete))


@override_settings(ROO_API_KEY=KEY, WEBSITE_ADAPTER_NEW_CONNECTIONS="on")
class BesideTheOlderCode(_Older):
    """The older code looks after the website until the very end."""

    def test_it_puts_nothing_new_there_from_the_press_on(self):
        self.website.capabilities = {"publishingReady": True}
        self.website.save()

        def refused(action):
            try:
                validate_authority(self.connection(), contract_for(self.website), action=action)
            except WebsiteAuthorityError as why:
                return why.code

        self.looked()
        self.assertEqual([refused(action) for action in ("publish", "merge", "setup")], [None] * 3)
        self.app.leave("remove_all")
        self.assertIsNone(refused("publish"), "whoever only takes articles off goes on writing")
        self.turn("needs_founder", problem="needs_review_on_github", again_in=3600)
        self.app.leave("disconnect_take_out")
        self.assertEqual([refused(action) for action in ("publish", "merge", "setup")], ["website_publishing_paused"] * 3)
        self.assertIsNone(refused("read"))
        self.app.leave("stay")
        self.assertIsNone(refused("publish"))

    @override_settings(ARTICLES_WEBSITE_REMOVAL_ENABLED=False)
    def test_the_older_lists_offer_to_take_one_off(self):
        def offered():
            journey, config = {}, OrganizationContentConfig.objects.get()
            project_owner(journey, SimpleNamespace(organization=self.website.organization, company=self.company, profile=SimpleNamespace(user=self.founder)), config)
            return journey["leavesHere"], journey["removalEnabled"]

        self.assertEqual(offered(), (True, False), "apart from the switch of the older removal")
        with override_settings(WEBSITE_ADAPTER_NEW_CONNECTIONS="off"):
            self.assertEqual(offered(), (False, False))
            WebsiteSetup.objects.create(connection=self.website)
            self.assertEqual(offered(), (True, False), "one that this app looks after")
            transition_connection(OrganizationContentConfig.objects.get(), action="disconnect", expected=contract_for(self.website))
            self.assertEqual(offered(), (False, False), "nothing comes off a website that isn't connected")

    def test_another_end_of_the_connection_ends_this_too(self):
        self.looked()
        self.app.leave("remove_all")
        self.worker.beat(self.worker.claim(), changes=[change(id=str(uuid.uuid4()))])
        later(minutes=4)
        transition_connection(OrganizationContentConfig.objects.get(), action="disconnect", expected=contract_for(self.connection()))
        self.assertIsNone(self.worker.claim())
        self.assertEqual({(row.imported, row.state) for row in WebsiteChange.objects.all()}, {(True, "live"), (False, "dropped")})

    def test_the_same_code_under_another_connection_brings_its_list_along(self):
        self.looked()
        again = WebsiteConnection.objects.create(organization=self.website.organization, repository_id=42, github_repo="ada/site", branch="main")
        self.assertEqual(follow(again), 3)
        self.assertFalse(website_adapter.on_new_path(again), "nobody asked for the new path")

    def test_the_check_that_github_runs(self):
        def key(github, **asks):
            job = self.worker.claim()
            with github:
                return self.worker.post(f"{job['id']}/token/", **asks).json()["workflows"]

        may, may_not = GitHub(), GitHub()
        may.may["workflows"] = "write"
        self.app.leaving()
        self.assertFalse(key(may, write=True), "to look nobody needs it")
        WebsiteJob.objects.all().delete()
        self.looked()
        self.app.leave("remove_all")
        self.assertTrue(key(may, write=True))
        for github, asks in ((may, {}), (may_not, {"write": True})):
            older_job = WebsiteJob.objects.get(kind=REMOVE)
            queue.WebsiteJob.objects.filter(pk=older_job.pk).update(state="queued", lease_until=None)
            website_adapter.access.forget("123")
            self.assertFalse(key(github, **asks))
