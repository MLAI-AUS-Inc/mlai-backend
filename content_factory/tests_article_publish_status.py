"""How far a written article is on its way to the website, and in which of a founder's lists it stands."""
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from content_factory.article_publish_status import advance_publish_status, article_bucket
from content_factory.models import ArticlePublishStatus, WrittenArticle
from content_factory.vibe_marketing_views import (
    _persist_article_memory_from_run,
    _recent_written_topics,
    _serialize_article_draft,
    _serialize_written_article,
    _written_article_identity_keys,
)
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

LIVE_AT = "https://mlai.au/articles/featured/article"
PR = "https://github.com/MLAI-AUS-Inc/mlai-au/pull/990"
PACKAGE = {"delivery_package": {"title": "My Article", "slug": "my-article", "target_keyword": "my keyword"}}


def written(slug="article", **about):
    """A written article that isn't in the database."""
    return WrittenArticle(**{"title": slug, "slug": slug, "category": "featured", "primary_keyword": slug, **about})


class AdvancePublishStatusTest(SimpleTestCase):
    def setUp(self):
        self.article = written()

    def test_advances_forward(self):
        self.assertEqual(advance_publish_status(self.article, ArticlePublishStatus.PR_OPEN), ["publish_status"])
        self.assertEqual(self.article.publish_status, ArticlePublishStatus.PR_OPEN)

    def test_never_downgrades_from_live(self):
        self.article.publish_status = ArticlePublishStatus.LIVE
        self.assertEqual(advance_publish_status(self.article, ArticlePublishStatus.WRITTEN), [])
        self.assertEqual(self.article.publish_status, ArticlePublishStatus.LIVE)

    def test_pr_open_and_pr_closed_flip_both_ways(self):
        self.article.publish_status = ArticlePublishStatus.PR_OPEN
        advance_publish_status(self.article, ArticlePublishStatus.PR_CLOSED)
        self.assertEqual(self.article.publish_status, ArticlePublishStatus.PR_CLOSED)
        advance_publish_status(self.article, ArticlePublishStatus.PR_OPEN)
        self.assertEqual(self.article.publish_status, ArticlePublishStatus.PR_OPEN)

    def test_merged_records_timestamp_once(self):
        merged_at = timezone.now()
        advance_publish_status(self.article, ArticlePublishStatus.MERGED, pr_merged_at=merged_at)
        self.assertEqual(self.article.pr_merged_at, merged_at)
        advance_publish_status(self.article, ArticlePublishStatus.MERGED, pr_merged_at=timezone.now())
        self.assertEqual(self.article.pr_merged_at, merged_at)

    def test_live_sets_verification_fields(self):
        self.assertIn("live_verified_at", advance_publish_status(self.article, ArticlePublishStatus.LIVE, live_url=LIVE_AT))
        self.assertEqual((self.article.live_url, self.article.canonical_url, self.article.canonical_path),
                         (LIVE_AT, LIVE_AT, "/articles/featured/article"))


class ArticleBucketTest(SimpleTestCase):
    def test_published_only_once_it_is_on_the_website(self):
        for about, bucket in (
            ({"publish_status": ArticlePublishStatus.WRITTEN}, "publishing"),
            ({"publish_status": ArticlePublishStatus.MERGED}, "publishing"),
            ({"publish_status": ArticlePublishStatus.MERGED, "on_main_verified_at": timezone.now()}, "published"),
            ({"publish_status": ArticlePublishStatus.LIVE}, "published"),
        ):
            with self.subTest(about):
                self.assertEqual(article_bucket(written(**about)), bucket)

    def test_the_list_shows_the_bucket_and_what_it_rests_on(self):
        now = timezone.now()
        shown = _serialize_written_article(written(published_at=now, publish_status=ArticlePublishStatus.MERGED,
            on_main_verified_at=now, merge_commit_sha="abc123", pr_number=990))
        self.assertEqual((shown["bucket"], shown["publishStatus"], shown["onMain"], shown["onMainAt"], shown["mergeCommitSha"],
                          shown["prNumber"], shown["liveUrl"]),
                         ("published", "merged", True, now.isoformat(), "abc123", 990, ""))


class PersistArticleMemoryStatusTest(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(domain="mlai.au", name="MLAI")
        self.run_row = ContentFactoryRun.objects.create(run_id="written", workflow="article_generation", domain="mlai.au",
            status=ContentFactoryRunStatus.COMPLETED, result=PACKAGE, run_request={"saved_article": True})

    def test_a_finished_article_is_written_and_nothing_more(self):
        article = _persist_article_memory_from_run(organization=self.organization, run=self.run_row)
        self.assertEqual((article.title, article.slug, article.publish_status, article.pr_url),
                         ("My Article", "my-article", ArticlePublishStatus.WRITTEN, None))
        self.assertIsNotNone(article.published_at)

    def test_a_late_report_takes_nothing_back(self):
        article = _persist_article_memory_from_run(organization=self.organization, run=self.run_row)
        WrittenArticle.objects.filter(pk=article.pk).update(publish_status=ArticlePublishStatus.LIVE, live_url=LIVE_AT, pr_url=PR)
        again = _persist_article_memory_from_run(organization=self.organization, run=self.run_row)
        again.refresh_from_db()
        self.assertEqual((again.pk, again.publish_status, again.live_url, again.pr_url), (article.pk, ArticlePublishStatus.LIVE, LIVE_AT, PR))


class ArticleDraftMutualExclusionTest(TestCase):
    """A topic with a written article must not also stand among the drafts."""

    def setUp(self):
        self.organization = Organization.objects.create(domain="mlai.au", name="MLAI")
        WrittenArticle.objects.create(organization=self.organization, title="My Article", slug="my-article",
                                      category="featured", primary_keyword="my keyword")
        self.written_keys = _written_article_identity_keys(self.organization)

    def draft(self, status, result=PACKAGE):
        run = ContentFactoryRun.objects.create(run_id=f"run-{ContentFactoryRun.objects.count()}", workflow="direct_generate",
            domain="mlai.au", status=status, result=result, run_request={"saved_article": True})
        return _serialize_article_draft(run, written_keys=self.written_keys)

    def test_only_what_is_still_being_written_stays_among_the_drafts(self):
        for status in (ContentFactoryRunStatus.FAILED, ContentFactoryRunStatus.BLOCKED, ContentFactoryRunStatus.COMPLETED):
            with self.subTest(status=status):
                self.assertIsNone(self.draft(status))
        self.assertIsNotNone(self.draft(ContentFactoryRunStatus.RUNNING))

    def test_an_attempt_about_something_else_stays_there(self):
        other = {"delivery_package": {"title": "Totally Different", "slug": "totally-different", "target_keyword": "different keyword"}}
        self.assertIsNotNone(self.draft(ContentFactoryRunStatus.FAILED, other))


class WrittenTopicCollapseTest(TestCase):
    """A shared keyword is not proof that two articles are the same one."""

    def setUp(self):
        self.organization = Organization.objects.create(domain="mlai.au", name="MLAI")

    def _article(self, slug, keyword, status):
        return WrittenArticle.objects.create(organization=self.organization, title=slug, slug=slug, category="featured",
                                             primary_keyword=keyword, publish_status=status)

    def test_shared_keyword_keeps_distinct_live_and_pending_articles(self):
        self._article("meetup-and", "ai meetup sydney", ArticlePublishStatus.LIVE)
        self._article("meetup-or", "ai meetup sydney", ArticlePublishStatus.PR_OPEN)
        self.assertEqual({topic["slug"]: topic["bucket"] for topic in _recent_written_topics(self.organization)},
                         {"meetup-and": "published", "meetup-or": "publishing"})

    def test_shared_keyword_keeps_distinct_drafts(self):
        self._article("draft-old", "same topic", ArticlePublishStatus.WRITTEN)
        self._article("draft-new", "same topic", ArticlePublishStatus.PR_OPEN)
        self.assertEqual([topic["slug"] for topic in _recent_written_topics(self.organization)], ["draft-new", "draft-old"])
