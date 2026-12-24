"""Drafts from before: each gets a page of its own, whatever its startup's website is like."""
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.core.cache import cache
from django.utils import timezone

from content_factory import article_publish_status, vibe_marketing_views as views
from content_factory.article_review_views import remote_review
from content_factory.founder_draft_views import POSTED_KEY
from content_factory.founder_journey_testing import _connect
from content_factory.founder_transitions import item_state
from content_factory.models import OrganizationContentConfig, WrittenArticle
from content_factory.p2_foundation import stamp_run_request
from content_factory.run_cancellation import DRAFT_DELETED_AT_KEY
from content_factory.system_stopped_runs import run_system_stopped_run_sweep
from content_factory.website_connections import contract_for, transition_connection
from content_factory.website_models import WebsiteConnection
from content_factory.website_removal_manifest import shown_articles
from founder_articles import deletion, older, publishing, runs, website
from founder_articles.models import Article
from founder_articles.tests.sample import article
from founder_articles.tests.test_runs import _OnNewPath, adapter
from roo.models import Ledger
import website_adapter
from website_adapter.models import WebsiteSetup
from workflow_runs.models import ContentFactoryRun

DAYS, LONG_AGO = timedelta(days=5), timedelta(days=200)
FOR_THE_WEBSITE = "review_draft"


class _FromBefore(_OnNewPath):
    # Runs carry a brief since the autumn. With one, only the first run of an article says which article it is.
    BRIEF = {"editorial_brief": {"audience_id": "RESIDENT", "audience_version": 1, "conversion_intent": "none", "no_offer_reason": "It only informs", "country": "AU",
                                 "reader_task": "Choose a tree for the street", "distinct_contribution": "Twelve streets, measured", "acceptance_criteria": ["Names the trees"]}}

    def setUp(self):
        super().setUp()
        self.connection, _ = _connect(self.organization, self.made.config, repo="example/website")
        self.setup = WebsiteSetup.objects.create(connection=self.connection)

    def draft(self, keyword="street trees", *, of=None, listed=True, way="content_only", workflow="article_revision", started=None, **how):
        """A draft of the older way, and its row in the older table when it was finished. `of` is the one it is a newer version of."""
        article_id = str(uuid4())
        website = {} if way == "content_only" else contract_for(self.connection)
        request = {**self.BRIEF, **website, "delivery_mode": way, "source_run_id": of.run_id if of else "research-1", **({} if of else {"analytics_article_id": article_id})}
        packaged = {"content_package": {"content_packaged": True, "title": keyword.capitalize()}}
        run = self.run_(marked=False, ended=how.pop("ended", DAYS), keyword=keyword, request=request, **{**packaged, "delivery_mode": way, **how})
        if of:
            run.workflow = workflow
            run.run_request = {key: value for key, value in run.run_request.items() if key not in ("topic", "target_keyword")}
        ContentFactoryRun.objects.filter(pk=run.pk).update(workflow=run.workflow, run_request=run.run_request, github_repo=website.get("github_repo", ""),
                                                           created_at=timezone.now() - started if started else run.created_at)
        if listed:
            row, new = WrittenArticle.objects.update_or_create(organization=self.organization, slug=keyword.replace(" ", "-"), defaults={
                "title": keyword.capitalize(), "category": "featured", "primary_keyword": keyword, "source_run_id": run.run_id})
            if new and not of:
                WrittenArticle.objects.filter(pk=row.pk).update(analytics_id=article_id)
        return run

    def sweep(self):
        """The next look at this startup, an hour later."""
        cache.clear()
        return runs.collect()["moved"]

    def here(self):
        return set(Article.objects.values_list("run__run_id", flat=True))


class MovingTests(_FromBefore):
    def test_a_draft_gets_its_page_whatever_became_of_the_website(self):
        websites = {
            "looked after here": lambda: None,
            "connected before there was this": self.setup.delete,
            "disconnected": lambda: WebsiteConnection.objects.update(state="disconnected"),
            "none": lambda: OrganizationContentConfig.objects.update(website_connection=None),
        }
        for name, happens in websites.items():
            with self.subTest(name):
                happens()
                run = self.draft(name)
                self.assertEqual(self.sweep(), 1)
                run.refresh_from_db()
                kept = runs.article_of(run)
                self.assertEqual((run.status, kept.document["title"], kept.organization), ("completed", article()["title"], self.organization))
        # Building every draft of a startup at once is not for this moment. Each is checked when it is changed or published.
        self.adapter.start_check.assert_not_called()
        self.assertEqual(self.sweep(), 0)

    def test_its_page_says_what_a_website_from_before_waits_for(self):
        run = self.draft()
        self.sweep()
        run.refresh_from_db()
        self.adapter = website_adapter      # The real one.
        self.setup.delete()
        for state, notice in (("connected", "one_press"), ("disconnected", "not_connected")):
            with self.subTest(state):
                WebsiteConnection.objects.update(state=state)
                self.assertEqual(self.get(f"articles/{runs.article_of(run).pk}").data["notice"], website.PLAIN_PAGE[notice])

    def test_nothing_moves_while_the_older_code_takes_articles_off_a_website(self):
        self.draft()
        self.adapter = adapter(on=False)
        self.assertEqual(self.sweep(), 0)
        self.asked_for.assert_not_called()
        self.adapter = adapter()
        self.assertEqual(self.sweep(), 1)

    def test_a_draft_that_waits_for_its_founder_waits_no_more(self):
        """The older way asked for an approval once everything was written. Here a draft is published from its own page."""
        for status in older.WAITS:
            with self.subTest(status):
                run = self.draft(status, listed=False, way=FOR_THE_WEBSITE, status=status, started=LONG_AGO, ended=LONG_AGO)
                ContentFactoryRun.objects.filter(pk=run.pk).update(approval_state="approval_required")
                self.assertEqual(self.sweep(), 1)
                run.refresh_from_db()
                self.assertEqual((run.status, run.approval_state), ("completed", "not_required"))
                said = self.get(f"vibe-marketing/runs/{run.run_id}").data
                self.assertEqual((said["article"]["id"], said["status"]), (str(runs.article_of(run).pk), "completed"))
                self.assertRegex(self.post(f"vibe-marketing/runs/{run.run_id}/approve", {}).data["detail"], "Update (the|your) app")

    def test_a_draft_for_the_website_moves_like_every_other(self):
        finished = self.draft(way=FOR_THE_WEBSITE)
        stopped, nothing = (self.draft(name, way=FOR_THE_WEBSITE, listed=False, status="blocked", content_package={}) for name in ("rain gardens", "green roofs"))
        self.found[nothing.run_id] = {}
        self.assertEqual(self.sweep(), 2)
        self.assertEqual(self.here(), {finished.run_id, stopped.run_id})
        nothing.refresh_from_db()
        self.assertTrue(views._article_restart_available(nothing), "nothing was written, so all that is left is another try")

    def test_nothing_is_too_old_that_nobody_published(self):
        finished, waits = self.draft(started=LONG_AGO, ended=LONG_AGO), self.draft("rain gardens", listed=False, status="approval_required", started=LONG_AGO, ended=LONG_AGO)
        self.draft("green roofs", listed=False, status="blocked", started=LONG_AGO, ended=LONG_AGO)
        self.assertEqual(self.sweep(), 2)
        self.assertEqual(self.here(), {finished.run_id, waits.run_id})

    def test_it_keeps_the_day_of_its_last_change(self):
        for name, ended in (("street trees", timedelta(days=40)), ("rain gardens", timedelta(days=2)), ("green roofs", timedelta(days=9))):
            self.draft(name, ended=ended, document={**article(), "title": name})
        self.kept(ended=timedelta(days=4), document={**article(), "title": "written here"})
        self.assertEqual(self.sweep(), 3)
        listed = publishing.listed(self.organization)
        self.assertEqual([row["title"] for row in listed], ["written here", "rain gardens", "green roofs", "street trees"])
        self.assertEqual([(timezone.now() - row["updatedAt"]).days for row in listed], [0, 2, 9, 40])
        self.assertEqual([(timezone.now() - row["createdAt"]).days for row in listed], [0, 2, 9, 40])

    def test_the_older_page_and_the_older_review_lead_to_it(self):
        run = self.draft()
        self.sweep()
        run.refresh_from_db()
        said = self.get(f"vibe-marketing/runs/{run.run_id}").data
        self.assertEqual(said["article"]["id"], str(runs.article_of(run).pk))
        answer = remote_review(run)
        self.assertEqual((answer.status_code, answer.data["code"]), (409, "article_moved"))
        # The apps leave out what has a page: they go by the run, which both lists name.
        self.assertEqual([row["runId"] for row in publishing.listed(self.organization)],
                         [row["runId"] for row in views._recent_written_topics(self.organization)])

    def test_of_each_article_only_the_newest_version_moves(self):
        first = self.draft()
        second = self.draft(of=first)
        other = self.draft("rain gardens")
        self.assertEqual(self.sweep(), 2)
        self.assertEqual(self.here(), {second.run_id, other.run_id})
        self.assertEqual(self.sweep(), 0)

    def test_nobody_is_reminded_to_read_an_earlier_version(self):
        first = self.draft()
        stamp_run_request(first.run_request, organization=self.organization)    # Nobody is written to about a run without it.
        first.save(update_fields=["run_request"])
        self.draft(of=first)

        def said():
            config = OrganizationContentConfig.objects.get(pk=self.made.config.pk)
            state = item_state(self.organization, first, config=config, now=timezone.now())
            return state["state"], state["ask"]

        self.assertEqual(self.sweep(), 1)
        self.assertEqual(said(), ("done", None))
        self.setup.delete()
        self.assertEqual(said(), ("your_turn", "review_draft"))

    def test_a_newer_version_that_stopped_counts_when_its_words_are_there(self):
        first = self.draft()
        second = self.draft(of=first, listed=False, status="blocked")
        self.draft(of=second, listed=False, status="failed", content_package={})
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.here(), {second.run_id}, "the last try may hold half a change only")
        # So that the older lists, and what publishing notes there, speak of the same article.
        self.assertEqual(shown_articles(self.organization).get().source_run_id, second.run_id)
        self.assertEqual(self.sweep(), 0)

    def test_a_newer_version_that_waits_for_its_founder_counts_too(self):
        first = self.draft()
        second = self.draft(of=first, listed=False, status="approval_required")
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.here(), {second.run_id})
        self.assertEqual(shown_articles(self.organization).get().source_run_id, second.run_id)

    def test_a_draft_waits_for_a_change_that_is_still_being_written(self):
        first, other = self.draft(), self.draft("rain gardens")
        change = self.draft(of=first, listed=False, status="running", ended=timedelta(minutes=2))
        # Both articles came from the same research. The other one has nothing to wait for.
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.here(), {other.run_id})
        ContentFactoryRun.objects.filter(pk=change.pk).update(status="completed")
        WrittenArticle.objects.filter(source_run_id=first.run_id).update(source_run_id=change.run_id)
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.here(), {other.run_id, change.run_id})

    def test_a_change_that_said_nothing_for_a_day_holds_up_nothing(self):
        first = self.draft()
        self.draft(of=first, listed=False, status="queued", ended=timedelta(hours=25))
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.here(), {first.run_id})

    def test_the_version_before_moves_when_the_newest_was_thrown_away(self):
        first = self.draft()
        second = self.draft(of=first)
        self.found[second.run_id] = {}
        self.assertEqual(runs.collect()["moved"], 0)
        WrittenArticle.objects.update(source_run_id=first.run_id)
        self.assertEqual(runs.collect()["moved"], 1)
        self.assertEqual(self.here(), {first.run_id})

    def test_a_draft_whose_pull_request_was_closed_moves(self):
        run = self.draft()
        WrittenArticle.objects.update(publish_status="pr_closed", pr_number=4)
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.here(), {run.run_id})

    def test_drafts_that_stopped_move_as_the_older_list_shows_them(self):
        first = self.draft(listed=False, status="blocked")
        whole = self.draft(listed=False, status="blocked")
        halfway = self.draft(listed=False, status="failed", content_package={})
        waits = self.draft("green roofs", listed=False, status="approval_required")
        again = self.draft("green roofs", listed=False, status="failed", content_package={})
        stopped = self.draft("rain gardens", listed=False, status="blocked")
        finished = self.draft("rain gardens")
        # With a brief, each attempt is an article of its own there. Without one, there is one for each topic: the best.
        moved = {one.run_id for one in ((first, whole, halfway, waits, again, stopped, finished) if self.BRIEF else (whole, waits, finished))}
        self.assertEqual(self.sweep(), len(moved))
        self.assertEqual(self.here(), moved)

    def test_what_is_no_draft_any_more_stays_where_it_is(self):
        def posted(run):
            self.made.config.refresh_from_db()
            self.made.config.pillar_strategy = {**(self.made.config.pillar_strategy or {}), POSTED_KEY: {run.run_id: {"url": "https://startup.example/a"}}}
            self.made.config.save(update_fields=["pillar_strategy"])

        def row(**values):
            return lambda run: WrittenArticle.objects.filter(source_run_id=run.run_id).update(**values)

        changes = {
            "it is live": row(publish_status="live", live_url="https://startup.example/a"),
            "it is in a pull request": row(publish_status="pr_open", pr_number=4),
            "the founder put it on the website": posted,
            "it was deleted": lambda run: ContentFactoryRun.objects.filter(pk=run.pk).update(result={**run.result, DRAFT_DELETED_AT_KEY: "2026-12-20T00:00:00Z"}),
            "it is being changed": lambda run: self.draft(of=run, listed=False, status="running", ended=timedelta(0)),
            "a newer version of what is live": lambda run: (row(publish_status="live", live_url="https://startup.example/a")(run), self.draft(of=run, listed=False)),
            "a newer version of what is live, which stopped": lambda run: (
                row(publish_status="live", live_url="https://startup.example/a")(run), self.draft(of=run, listed=False, status="blocked")),
            "a newer version of what went live long ago, which waits for its founder": lambda run: (
                row(publish_status="live", live_url="https://startup.example/a")(run), self.draft(of=run, listed=False, status="approval_required"),
                ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - LONG_AGO)),
            "nobody asked for it any more": lambda run: ContentFactoryRun.objects.filter(pk=run.pk).update(status="cancelled"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                change(self.draft())
                self.assertEqual(self.sweep(), 0)
                WrittenArticle.objects.all().delete()
                ContentFactoryRun.objects.all().delete()

    def test_a_deleted_article_does_not_come_back_in_an_older_version(self):
        newest = self.draft(of=self.draft())
        self.sweep()
        newest.refresh_from_db()
        deletion.delete(runs.article_of(newest))
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.here(), {newest.run_id})

    def test_a_draft_that_the_writer_threw_away_is_asked_for_once(self):
        run = self.draft()
        self.found[run.run_id] = {}
        runs.collect()
        self.draft("rain gardens", document=False)      # Something new, so the startup is looked at again at once.
        self.assertEqual(runs.collect()["moved"], 0)
        self.assertEqual([call.args[0] for call in self.asked_for.call_args_list].count(run.run_id), 1)
        self.assertFalse(runs.marked(run))

    def test_one_that_breaks_does_not_hold_up_the_others(self):
        broken, unreadable, good = self.draft(), self.draft("rain gardens"), self.draft("green roofs")
        self.found[unreadable.run_id] = {"complete": True, "document": {"title": "No parts"}}
        answers = self.asked_for.side_effect
        self.asked_for.side_effect = lambda run_id: 1 / 0 if run_id == broken.run_id else answers(run_id)
        with self.assertLogs("founder_articles.older", "ERROR"):
            said = runs.collect()
        self.assertEqual((said["moved"], said["broken"]), (1, 1))
        self.assertEqual(self.here(), {good.run_id})

    def test_a_startup_that_breaks_does_not_hold_up_the_others(self):
        self.draft()
        with mock.patch.object(older, "_drafts", side_effect=RuntimeError("odd")), self.assertLogs("founder_articles.older", "ERROR"):
            self.assertEqual(older.move(timezone.now(), time_is_up=lambda: False)["broken"], 1)

    def test_what_there_was_no_time_for_comes_next_minute(self):
        self.draft()
        self.draft("rain gardens")
        clock = iter([False, False, True, True])
        self.assertEqual(older.move(timezone.now(), time_is_up=lambda: next(clock))["moved"], 1)
        self.assertEqual(older.move(timezone.now(), time_is_up=lambda: False)["moved"], 1)


class WithoutABriefTests(MovingTests):
    """The same for runs from before there were briefs: the older lists know those by their topic alone."""
    BRIEF = {}

    def test_a_topic_that_is_being_written_again_waits(self):
        self.draft()
        self.run_(marked=False, status="running")
        self.assertEqual(self.sweep(), 0)

    def test_a_deleted_article_does_not_come_back_in_an_older_attempt(self):
        self.draft(listed=False, status="blocked")
        newest = self.draft(listed=False, status="blocked")
        self.sweep()
        newest.refresh_from_db()
        deletion.delete(runs.article_of(newest))
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.here(), {newest.run_id})


class AtGitHubTests(_FromBefore):
    """The older way took a draft for a website to GitHub. What is there must not turn up a second time."""
    LINK = "https://github.com/example/website/pull/4"

    def setUp(self):
        super().setUp()
        self.said = None
        self.github = self.replace(article_publish_status, "_github_pr_state", side_effect=lambda link, config: self.said and {
            "status": self.said, "number": 4, "merged_at": timezone.now() if self.said == "merged" else None, "merge_commit_sha": "c1", "base_ref": "main"})

    def known(self, how):
        """A draft that is in a pull request, and who knows about it."""
        run = self.draft(way=FOR_THE_WEBSITE, **({"pr_url": self.LINK} if how == "the run" else {}))
        if how == "the older table":
            WrittenArticle.objects.update(publish_status="pr_open", pr_number=4, pr_url=self.LINK)
        if how == "the run that took it there":
            self.draft(of=run, listed=False, way="publish_code", workflow="direct_generate", pr_url=self.LINK)
        return run

    def test_only_what_was_closed_there_is_a_draft_again(self):
        for how in ("the older table", "the run", "the run that took it there"):
            with self.subTest(how):
                run = self.known(how)
                for self.said in (None, "pr_open"):
                    self.assertEqual(self.sweep(), 0)
                self.said = "pr_closed"
                self.assertEqual(self.sweep(), 1)
                self.assertEqual(self.here(), {run.run_id})
                self.assertIn(WrittenArticle.objects.get().publish_status, ("written", "pr_closed"))
                Article.objects.all().delete()
                WrittenArticle.objects.all().delete()
                ContentFactoryRun.objects.all().delete()

    def test_a_website_that_is_no_longer_connected_keeps_no_draft_from_its_founder(self):
        for how in ("the older table", "the run"):
            with self.subTest(how):
                run = self.known(how)
                WebsiteConnection.objects.update(state="disconnected")
                self.said = "pr_open"
                self.assertEqual(self.sweep(), 0, "GitHub may still answer, and then its word counts")
                self.said = None
                self.assertEqual(self.sweep(), 1)
                self.assertIn(run.run_id, self.here())
                WebsiteConnection.objects.update(state="connected")
                WrittenArticle.objects.all().delete()

    def test_what_was_merged_there_is_no_draft_and_nobody_asks_again(self):
        self.known("the older table")
        self.said = "merged"
        self.assertEqual((self.sweep(), self.sweep()), (0, 0))
        self.assertEqual((WrittenArticle.objects.get().publish_status, self.github.call_count), ("merged", 1))

    def test_github_is_not_asked_all_the_time(self):
        self.known("the run")
        for name in ("rain gardens", "green roofs"):
            self.draft(name)            # Something new, so the startup is looked at again at once.
            self.assertEqual(runs.collect()["moved"], 1)
        self.assertEqual(self.github.call_count, 1)

    def test_a_draft_that_was_never_there_needs_no_question(self):
        self.draft(way=FOR_THE_WEBSITE)
        self.assertEqual(self.sweep(), 1)
        self.github.assert_not_called()


class WebsiteChangesTests(_FromBefore):
    """What becomes of an older article when its website changes, before a sweep comes by."""
    # Whether a brief still fits its startup's readers has tests of its own.
    BRIEF = {}

    def setUp(self):
        super().setUp()
        self.setup.delete()
        WebsiteConnection.objects.update(authorized_by=self.user)

    def begun(self, name, status, **request):
        """An article for this website that isn't finished, as the older way asks for it."""
        run = self.draft(name, listed=False, way=FOR_THE_WEBSITE, status=status, content_package={})
        ContentFactoryRun.objects.filter(pk=run.pk).update(workflow="direct_generate", run_request={**run.run_request, **request})
        return run

    def change(self, action):
        self.connection.refresh_from_db()
        return transition_connection(OrganizationContentConfig.objects.get(website_connection=self.connection), action=action,
                                     expected=contract_for(self.connection), verified_reconnect=True)

    def state(self, *some):
        return [ContentFactoryRun.objects.get(pk=run.pk).status for run in some]

    def test_a_draft_that_waits_for_its_founder_is_theirs_whatever_happens(self):
        waits, works = self.begun("street trees", "approval_required"), self.begun("rain gardens", "running")
        sent = self.draft(of=waits, listed=False, way="publish_code", workflow="direct_generate", status="approval_required")
        for action in ("reconnect", "reset", "disconnect", "revoke"):
            with self.subTest(action):
                WebsiteConnection.objects.update(state="connected")
                ContentFactoryRun.objects.filter(pk__in=(works.pk, sent.pk)).update(status="approval_required")
                ContentFactoryRun.objects.filter(pk=works.pk).update(status="running")
                asked = self.change(action).payload
                self.assertEqual(self.state(waits, works, sent), ["approval_required", "cancelled", "cancelled"])
                self.assertEqual(set(asked["cancel_run_ids"]), {works.run_id, sent.run_id}, "and no points go back for a draft they keep")
                self.assertIn(waits.run_id, asked["stop_preview_run_ids"], "its older preview was a build of that website")
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.here(), {waits.run_id})

    def test_a_purge_takes_it(self):
        waits = self.begun("street trees", "approval_required")
        self.change("purge")
        self.assertEqual(self.state(waits), ["cancelled"])
        self.assertEqual(self.sweep(), 0)

    def test_the_question_how_to_deliver_it_answers_itself(self):
        """The older way asked that before it wrote anything. So the article is written here, for the points it was paid with."""
        paid = Ledger.objects.create(user=self.user, kind="SPEND", source="CONTENT_FACTORY", delta=-12, reference_id="paid-1")
        asks = self.begun("street trees", "awaiting_delivery_mode", requested_by_slack_user_id=views.founder_actor_id_for_user(self.user),
                          roo_points_authorized=True, roo_points_action="article_generation", roo_points_cost=12, roo_points_billing_status="charged", roo_points_ledger_id=str(paid.pk))
        self.replace(views, "_refresh_article_editorial_payload", return_value=None)
        charge = self.replace(views, "_charge_roo_points_for_article")
        new = self.run_(status="queued", document=False)
        queued = self.replace(views, "_queue_content_factory_run", return_value=new)
        self.change("reconnect")
        self.assertEqual(self.state(asks), ["cancelled"])
        self.assertEqual(run_system_stopped_run_sweep()["decided"], {"restarted": 1})
        asked = queued.call_args.kwargs["payload"]
        self.assertEqual((asked["target_keyword"], asked["delivery_mode"], asked["github_repo"], asked[runs.MARK]), ("street trees", "content_only", "", True))
        self.assertEqual((asked["roo_points_billing_status"], asked["roo_points_ledger_id"]), ("reused", str(paid.pk)))
        charge.assert_not_called()
