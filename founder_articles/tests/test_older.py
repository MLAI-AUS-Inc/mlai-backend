"""Drafts from before: each gets a page of its own once its startup's website is looked after here."""
from datetime import timedelta
from uuid import uuid4

from django.core.cache import cache
from django.utils import timezone

from content_factory import vibe_marketing_views as views
from content_factory.article_review_views import remote_review
from content_factory.founder_draft_views import POSTED_KEY
from content_factory.founder_journey_testing import _connect
from content_factory.founder_transitions import item_state
from content_factory.models import OrganizationContentConfig, WrittenArticle
from content_factory.run_cancellation import DRAFT_DELETED_AT_KEY
from content_factory.website_removal_manifest import shown_articles
from founder_articles import deletion, publishing, runs
from founder_articles.models import Article
from founder_articles.tests.sample import article
from founder_articles.tests.test_runs import _OnNewPath
from website_adapter.models import WebsiteSetup
from workflow_runs.models import ContentFactoryRun

PACKAGED = {"content_package": {"content_packaged": True, "title": "Street trees"}}
DAYS = timedelta(days=5)


class _FromBefore(_OnNewPath):
    # Runs carry a brief since the autumn. With one, only the first run of an article says which article it is.
    BRIEF = {"editorial_brief": {"reader_task": "Choose a tree for the street"}}

    def setUp(self):
        super().setUp()
        self.connection, _ = _connect(self.organization, self.made.config, repo="example/website")
        self.setup = WebsiteSetup.objects.create(connection=self.connection)

    def draft(self, keyword="street trees", *, of=None, listed=True, **how):
        """A draft of the older way, and its row in the older table when it was finished. `of` is the one it is a newer version of."""
        article_id = str(uuid4())
        request = {**self.BRIEF, "source_run_id": of.run_id if of else "research-1", **({} if of else {"analytics_article_id": article_id})}
        run = self.run_(marked=False, ended=how.pop("ended", DAYS), keyword=keyword, request=request, **{**PACKAGED, **how})
        if of:
            run.workflow = "article_revision"
            run.run_request = {key: value for key, value in run.run_request.items() if key not in ("topic", "target_keyword")}
            ContentFactoryRun.objects.filter(pk=run.pk).update(workflow=run.workflow, run_request=run.run_request)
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
    def test_a_draft_gets_its_page_once_the_website_is_looked_after_here(self):
        run = self.draft()
        self.setup.delete()
        self.assertEqual(self.sweep(), 0)
        self.asked_for.assert_not_called()

        WebsiteSetup.objects.create(connection=self.connection)
        self.assertEqual(self.sweep(), 1)
        run.refresh_from_db()
        kept = runs.article_of(run)
        self.assertEqual((run.status, kept.document["title"], kept.organization), ("completed", article()["title"], self.organization))
        # Building every draft of a startup at once is not for this moment. Each is checked when it is changed or published.
        self.adapter.start_check.assert_not_called()
        self.assertEqual(self.sweep(), 0)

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
        self.assertEqual(self.here(), {second.run_id})
        # So that the older lists, and what publishing notes there, speak of the same article.
        self.assertEqual(shown_articles(self.organization).get().source_run_id, second.run_id)
        self.assertEqual(self.sweep(), 0)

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
        older = self.draft(listed=False, status="blocked")
        newest = self.draft(listed=False, status="blocked")
        self.draft(listed=False, status="failed", content_package={})
        stopped = self.draft("rain gardens", listed=False, status="blocked")
        finished = self.draft("rain gardens")
        # With a brief, each attempt is an article of its own there. Without one, there is one for each topic.
        moved = {one.run_id for one in ((older, newest, stopped, finished) if self.BRIEF else (newest, finished))}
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
            "it was made for the website itself": lambda run: ContentFactoryRun.objects.filter(pk=run.pk).update(
                run_request={**run.run_request, "delivery_mode": "review_draft"}),
            "it is being changed": lambda run: self.draft(of=run, listed=False, status="running", ended=timedelta(0)),
            "a newer version of what is live": lambda run: (row(publish_status="live", live_url="https://startup.example/a")(run), self.draft(of=run, listed=False)),
            "a newer version of what is live, which stopped": lambda run: (
                row(publish_status="live", live_url="https://startup.example/a")(run), self.draft(of=run, listed=False, status="blocked")),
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
