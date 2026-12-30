"""The rest of MLAI knows which articles are live: it reads an older table, and that says what is on the website."""
from datetime import date, datetime, timezone
from unittest.mock import patch

from django.test import TestCase, override_settings

from community_chat.volunteer.badges.rules.founder import FirstLiveArticle
from content_analytics.models import ArticleAnalyticsLocation
from content_analytics.services.reports import build_article_performance_payload
from content_factory.article_editorial import upsert_written_article
from content_factory.article_placements import current_articles
from content_factory.founder_journey_alerts import alerts_since
from content_factory.models import WrittenArticle
from content_factory.vibe_marketing_views import _baseline_published_articles, _serialize_written_article
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from .. import publishing, registry, tell
from ..models import WebsiteChange, WebsiteSetup
from ..put_back import heard_from_github
from .support import KEY, change, later, startup
from .test_leaving import _OnTheirWebsite

SEEN = datetime(2026, 12, 23, 5, 2, tzinfo=timezone.utc)


class _Registry(_OnTheirWebsite):
    """A founder whose articles came from the writer, which made a row for each of them."""

    def begin(self, **values):
        super().begin(**values)
        self.startup = self.website.organization
        Organization.objects.filter(pk=self.startup.pk).update(domain="example.test")
        self.startup.refresh_from_db()
        for article in (self.one, self.two):
            self.from_the_writer(article)

    def from_the_writer(self, article, *, finished=True, **values):
        run = ContentFactoryRun.objects.create(**{
            "run_id": f"run-{article.pk}", "organization": self.startup, "domain": self.startup.domain, "workflow": "direct_generate",
            "status": "completed" if finished else "failed", "run_request": {"target_keyword": article.title.lower()}, **values})
        article.run = run.run_id
        if finished:
            upsert_written_article(organization=self.startup, slug=article.title.lower().replace(" ", "-"), source_run_id=run.run_id, defaults={
                "title": article.title, "category": "featured", "primary_keyword": article.title.lower(), "published_at": SEEN, "publish_status": "written"})

    def turn(self, state, **answer):
        with self.captureOnCommitCallbacks(execute=True):
            return super().turn(state, **answer)

    def row(self, article):
        return WrittenArticle.objects.get(organization=self.startup, source_run_id=article.run)

    def says(self, article):
        row = self.row(article)
        return row.publish_status, row.live_url

    def everybody(self):
        """What the brief, the check whether assistants cite an article and an older app's list call live."""
        brief = {each["title"] for each in build_article_performance_payload(self.startup, date(2026, 12, 24))["articles"]}
        cited = {each["title"] for each in _baseline_published_articles(self.startup)}
        listed = {row["title"] for row in map(_serialize_written_article, current_articles(self.startup)) if row["bucket"] == "published"}
        self.assertEqual(brief, cited)
        self.assertEqual(brief, listed)
        return brief


@override_settings(ROO_API_KEY=KEY)
class Registry(_Registry, TestCase):
    def setUp(self):
        self.begin()

    def test_directory_adoption_keeps_known_history_without_promoting_other_legacy_timestamps(self):
        with override_settings(ARTICLES_DIRECTORY_V1_ENABLED=True):
            registry.follow(self.website.pk)
            self.assertEqual(self.says(self.one), ("written", None))
        registry.follow(self.website.pk)
        before = self.says(self.one)
        self.assertEqual(before[0], "live")
        with override_settings(ARTICLES_DIRECTORY_V1_ENABLED=True):
            registry.follow(self.website.pk)
            self.assertEqual(self.says(self.one), before)

    def test_an_article_is_live_there_once_we_saw_its_page(self):
        WebsiteChange.objects.all().delete()
        self.app.press(self.one)
        there = self.article_change(self.one, state="live", landed={"commit": "c1", "at": "2026-12-23T05:00:00+00:00"})
        self.turn("later", again_in=15, changes=[there])
        self.assertEqual((self.says(self.one), self.everybody()), (("written", None), set()), "it is in their code, and no visitor has it yet")
        later(seconds=15)
        self.turn("done", changes=[{"id": there["id"], "landed": {"address": "https://example.test/blog/how-to-pitch", "seen_live_at": SEEN.isoformat()}}])
        row = self.row(self.one)
        self.assertEqual((row.publish_status, row.live_url, row.article_url, row.canonical_url, row.canonical_path, row.live_verified_at, row.on_main_verified_at, row.on_main_commit_sha),
                         ("live", *["https://example.test/blog/how-to-pitch"] * 3, "/blog/how-to-pitch", SEEN, SEEN, "c1"))
        self.assertEqual((row.pr_url, row.pr_number, row.pr_merged_at), (None, None, None), "older code would look after a pull request")
        self.assertEqual((self.everybody(), self.says(self.two)), ({"How to pitch"}, ("written", None)))
        self.assertEqual(ArticleAnalyticsLocation.objects.get(article=row, valid_to=None).canonical_url, "https://example.test/blog/how-to-pitch", "its visitors are counted there")
        hits, *_ = FirstLiveArticle().scan(after=None, until=datetime(2026, 12, 24, tzinfo=timezone.utc), limit=10)
        self.assertEqual([(hit.user_id, hit.badge_id) for hit in hits], [(self.founder.pk, "articles.page")])

    def test_an_edit_changes_its_title_and_not_the_day_it_went_live(self):
        registry.follow(self.website.pk)
        self.one.title, self.one.version = "How to pitch better", "v2"
        self.app.press(self.one)
        edit = self.article_change(self.one, kind="article_edit", state="live", replaces=self.rows[str(self.one.pk)], made={"addresses": ["/blog/how-to-pitch"], "files": []},
                                   landed={"commit": "c9", "at": "2026-12-24T01:00:00+00:00"})
        self.turn("later", again_in=15, changes=[edit])
        self.assertEqual(self.says(self.one), ("live", "https://example.test/blog/how-to-pitch"), "the version before is still there")
        later(seconds=15)
        self.turn("done", changes=[{"id": edit["id"], "landed": {"address": "https://example.test/blog/how-to-pitch", "seen_live_at": "2026-12-24T01:02:00+00:00"}}])
        row = self.row(self.one)
        self.assertEqual((row.title, row.live_verified_at, row.on_main_commit_sha), ("How to pitch better", SEEN, "c1"))

    def test_one_that_comes_off_is_live_nowhere(self):
        registry.follow(self.website.pk)
        self.assertEqual(self.everybody(), {"How to pitch", "How to hire"})
        before = {name: getattr(self.row(self.one), name) for name in ("title", "slug", "primary_keyword", "published_at", "analytics_id")}
        self.app.leave("remove_article", self.one)
        self.turn("done", changes=[self.gone(self.one)], result=self.told(self.one))
        row = self.row(self.one)
        self.assertEqual({name: getattr(row, name) for name in registry._NOWHERE}, registry._NOWHERE)
        self.assertEqual({name: getattr(row, name) for name in before}, before)
        self.assertEqual(self.everybody(), {"How to hire"})

        again = self.live(self.one, made={"addresses": ["/articles/how-to-pitch"], "files": change()["made"]["files"]})
        self.app.press(self.one)
        self.turn("done", changes=[again])
        self.assertEqual((self.says(self.one), self.everybody()), (("live", "https://example.test/articles/how-to-pitch"), {"How to pitch", "How to hire"}))

    def test_a_disconnect_that_leaves_them_there_and_one_that_takes_them_out(self):
        registry.follow(self.website.pk)
        self.app.leave("disconnect_keep")
        self.turn("done", result={"kept": 2})
        self.assertEqual(self.everybody(), {"How to pitch", "How to hire"}, "they are still on their website")
        self.app.leave("disconnect_take_out")
        self.assertEqual(self.everybody(), {"How to pitch", "How to hire"})

    def test_everything_taken_out(self):
        registry.follow(self.website.pk)
        self.app.leave("disconnect_take_out")
        self.turn("done", changes=[self.gone(self.one, self.two, page=True)], result=self.told(self.one, self.two, articles_page="gone"))
        self.assertEqual(self.everybody(), set())

    def test_one_that_somebody_put_back_on_github_is_live_there_again_once_we_saw_its_page(self):
        self.presses(self.one)
        registry.follow(self.website.pk)
        before = self.says(self.one)
        self.app.leave("remove_article", self.one)
        self.turn("done", changes=[{**self.gone(self.one), "landed": {"pull_request": 9}}], result=self.told(self.one))
        self.assertEqual(self.everybody(), {"How to hire"})
        with self.captureOnCommitCallbacks(execute=True):
            heard_from_github("pull_request", {"action": "closed", "repository": {"id": 42}, "pull_request": {"merged": True, "body": "Reverts ada/site#9", "base": {"ref": "main"}}})
        self.assertEqual(self.everybody(), {"How to hire"}, "their host has yet to build it")
        self.is_found(self.one, says=before)

    def is_found(self, article, *, says):
        self.turn("done", changes=[{"id": self.rows[str(article.pk)], "landed": {"seen_live_at": "2026-12-24T01:02:00+00:00"}}])
        self.assertEqual((self.everybody(), self.says(article)), ({"How to pitch", "How to hire"}, says))

    def test_one_that_went_with_an_earlier_version_is_live_nowhere_until_it_is_back(self):
        """A worker saw in their code that it went, and that it came again."""
        self.presses(self.one)
        registry.follow(self.website.pk)
        before = self.says(self.one)
        for how in ({"state": "taken_back"}, {"state": "live", "landed": {"seen_live_at": ""}}):
            heard_from_github("push", {"repository": {"id": 42}, "ref": "refs/heads/main", "after": "f" * 40, "commits": [
                {"message": f"Reverted to commit {'d' * 40}", "removed": ["blog/one.webp"]}]})
            job = self.worker.claim()
            with self.captureOnCommitCallbacks(execute=True):
                self.worker.beat(job, changes=[{"id": self.rows[str(self.one.pk)], **how}])
                self.worker.finish(job, "done", result={"looked_at": "f" * 40})
            self.assertEqual(self.everybody(), {"How to hire"})
        self.is_found(self.one, says=before)

    def test_a_page_that_we_could_not_open_is_not_called_live(self):
        WebsiteChange.objects.all().delete()
        self.app.press(self.one)
        self.turn("done", result={"opened": False}, changes=[self.article_change(self.one, state="live", landed={"commit": "c1", "address": "https://example.test/blog/how-to-pitch"})])
        self.assertEqual((self.app.see(self.one)["state"], self.says(self.one)), ("live", ("written", None)))
        self.assertEqual(self.app.see(self.one)["words"], "It is in your website's code. We couldn't check it on your website.")
        WebsiteSetup.objects.filter(pk=self.website.pk).update(facts={"host": "replit", "publishes_by_hand": True})
        self.assertIn("Replit shows the change once you press", self.app.see(self.one)["words"])

    def test_a_draft_of_a_run_that_stopped_gets_a_row_when_it_is_live(self):
        three, other = self.written.write("How to sell"), self.written.write("How to sell")
        self.from_the_writer(three, finished=False)
        self.from_the_writer(other)             # They asked for it once more, and the writer calls it the same.
        self.record(self.live(three))
        registry.follow(self.website.pk)
        row = self.row(three)
        self.assertEqual((row.publish_status, row.title, row.slug, row.primary_keyword, row.run.run_id, row.live_verified_at, row.published_at),
                         ("live", "How to sell", "blog/how-to-sell", "how to sell", three.run, SEEN, SEEN))
        self.assertEqual(self.says(other), ("written", None))
        self.record({**self.live(other), "landed": {**self.live(other)["landed"], "address": "https://example.test/blog/how-to-sell-2"}})
        registry.follow(self.website.pk)
        self.assertEqual((self.says(three)[1], self.says(other)[1]), ("https://example.test/blog/how-to-sell", "https://example.test/blog/how-to-sell-2"))

    def test_one_that_the_registry_refuses_holds_up_no_other(self):
        three = self.written.write("How to sell")
        self.from_the_writer(three, finished=False, domain="another.test")
        self.record(self.live(three))
        with self.assertLogs(registry.logger, "WARNING") as logs:
            registry.follow(self.website.pk)
        self.assertIn("article_registry_refused", logs.output[0])
        self.assertEqual(self.everybody(), {"How to pitch", "How to hire"})

    def test_a_long_address(self):
        address = f"https://example.test/blog/{'how-to-pitch-' * 20}"
        self.record({**self.live(self.one), "landed": {**self.live(self.one)["landed"], "address": address, "at": "2026-12-24T01:00:00+00:00"}})
        registry.follow(self.website.pk)
        row = self.row(self.one)
        self.assertEqual((row.publish_status, row.live_url, row.article_url, row.canonical_url), ("live", None, None, address))

    def test_what_did_not_come_from_here_stays_as_it_is(self):
        """An article that the older code published, one of another startup, and one that is only written."""
        older = WrittenArticle.objects.create(organization=self.startup, title="From before", slug="from-before", category="featured", primary_keyword="before", source_run_id="older-run",
                                              publish_status="live", live_url="https://example.test/blog/from-before", pr_url="https://github.com/ada/site/pull/3", live_verified_at=SEEN)
        other = WrittenArticle.objects.create(organization=startup(None).organization, title="Theirs", slug="theirs", category="featured", primary_keyword="theirs",
                                              source_run_id=self.one.run, publish_status="live", live_url="https://other.test/theirs")
        self.record({**change(article_id=str(older.pk), state="live", imported=True), "landed": {"at": "2026-11-01T00:00:00+00:00", "address": "https://example.test/blog/from-before"}})
        three = self.written.write("How to sell")
        self.from_the_writer(three)
        before = list(WrittenArticle.objects.filter(pk__in=(older.pk, other.pk, self.row(three).pk)).order_by("pk").values())
        self.app.leave("remove_all")
        self.turn("done", changes=[{**self.gone(self.one, self.two, page=True)}], result=self.told(self.one, self.two))
        self.assertEqual(list(WrittenArticle.objects.filter(pk__in=(older.pk, other.pk, self.row(three).pk)).order_by("pk").values()), before)

    def test_a_late_report_of_the_writer_leaves_it_as_it_is(self):
        """The writer's own report can come late or twice."""
        registry.follow(self.website.pk)
        before = self.says(self.one)
        upsert_written_article(organization=self.startup, slug="how-to-pitch", source_run_id=self.one.run, defaults={
            "title": "How to pitch", "category": "featured", "primary_keyword": "how to pitch", "published_at": SEEN, "publish_status": "written"})
        self.assertEqual(self.says(self.one), before)

    def test_nothing_on_a_website_goes_by_it(self):
        """A turn is saved whatever happens there, and the minute after a job ended it is caught up with."""
        WebsiteChange.objects.all().delete()
        self.app.press(self.one)
        with patch.object(registry, "what_is_on", side_effect=RuntimeError("gone wrong")), self.assertLogs(registry.logger, "ERROR"):
            self.turn("done", changes=[self.live(self.one)])
        self.assertEqual((self.app.see(self.one)["state"], self.says(self.one)), ("live", ("written", None)))
        self.assertLess(alerts_since(), self.jobs()[0].created_at)
        tell.sweep()
        self.assertEqual(self.says(self.one), ("live", "https://example.test/blog/how-to-pitch"))
        with patch.object(registry, "_follow") as follow:
            tell.sweep()
        follow.assert_not_called()

    def test_a_backend_without_articles(self):
        with patch.object(publishing, "_written", return_value=None):
            registry.follow(self.website.pk)
        self.assertEqual(self.says(self.one), ("written", None))
