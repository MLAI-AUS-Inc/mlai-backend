import importlib
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from content_factory.models import (
    ArticlePublishStatus,
    KeywordStatus,
    OrganizationContentConfig,
    ResearchedKeyword,
    WrittenArticle,
)
from content_factory.topic_coverage import build_topic_coverage_memory
from content_factory.vibe_marketing_views import (
    _article_draft_group_members,
    _bootstrap_state_fingerprint,
    _keyword_is_available_for_topic_picker,
    _persist_article_memory_from_run,
    _recent_article_drafts,
    _serialize_written_article,
)
from founder_articles import store
from founder_articles.tests import sample
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus

User = get_user_model()

REMOTE_OK = {"status": "cancelled"}
REMOTE_TERMINAL_409 = {"error": "Run is terminal.", "content_factory_status_code": 409, "retryable": False}


def _delivery_result(slug, title, keyword, **extra):
    result = {
        "delivery_package": {"title": title, "slug": slug, "target_keyword": keyword},
    }
    result.update(extra)
    return result


class WrittenArticleDiscardTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="founder-discard@example.com",
            password="password",
            role="participant",
        )
        self.profile = VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)
        self.organization = Organization.objects.create(name="MLAI", domain="mlai.au")
        self.company = VibeRaisingCompany.objects.create(
            profile=self.profile,
            organization=self.organization,
            name="MLAI",
            domain="mlai.au",
            registered=True,
        )
        self.profile.active_company = self.company
        self.profile.save(update_fields=["active_company", "updated_at"])
        self.config = OrganizationContentConfig.objects.create(
            organization=self.organization, github_repo="MLAI-AUS-Inc/mlai-au"
        )
        self.client.force_authenticate(user=self.user)

        remote_patcher = mock.patch(
            "content_factory.vibe_marketing_views._call_content_factory_run_action",
            return_value=REMOTE_OK,
        )
        self.mock_remote = remote_patcher.start()
        self.addCleanup(remote_patcher.stop)

    def _discard_url(self, article):
        return f"/api/v1/vibe-marketing/written-articles/{article.id}/discard/"

    def _article(self, slug="meetup-article", title="AI Meetup Article", keyword="ai meetup", **overrides):
        fields = {
            "organization": self.organization,
            "title": title,
            "slug": slug,
            "category": "featured",
            "primary_keyword": keyword,
        }
        fields.update(overrides)
        return WrittenArticle.objects.create(**fields)

    def _keyword(self, article, text="ai meetup", **overrides):
        fields = {
            "organization": self.organization,
            "keyword": text,
            "keyword_normalized": text,
            "status": KeywordStatus.WRITTEN,
            "written_article": article,
            "cooldown_until": timezone.now() + timedelta(days=30),
        }
        fields.update(overrides)
        return ResearchedKeyword.objects.create(**fields)

    def _run(self, run_id, *, status=ContentFactoryRunStatus.COMPLETED, result=None, **request):
        return ContentFactoryRun.objects.create(
            run_id=run_id,
            workflow="article_generation",
            domain="mlai.au",
            status=status,
            run_request={"saved_article": True, **request},
            result=result if result is not None else {},
        )

    def test_discard_written_article_full_cleanup(self):
        article = self._article(source_run_id="run-root")
        keyword = self._keyword(article)
        root = self._run("run-root", result=_delivery_result("meetup-article", "AI Meetup Article", "ai meetup"))
        again = self._run("run-again", status=ContentFactoryRunStatus.RUNNING, target_keyword="ai meetup")

        response = self.client.post(self._discard_url(article))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["discarded"])
        self.assertCountEqual(response.data["cancelledRunIds"], ["run-root", "run-again"])
        self.assertFalse(WrittenArticle.objects.filter(pk=article.pk).exists())

        root.refresh_from_db()
        again.refresh_from_db()
        self.assertEqual(root.status, ContentFactoryRunStatus.CANCELLED)
        self.assertEqual(again.status, ContentFactoryRunStatus.CANCELLED)

        keyword.refresh_from_db()
        self.assertEqual(keyword.status, KeywordStatus.PENDING)
        self.assertIsNone(keyword.written_article)
        self.assertIsNone(keyword.cooldown_until)

        coverage = build_topic_coverage_memory(self.organization)
        self.assertTrue(_keyword_is_available_for_topic_picker(keyword, coverage_memory=coverage))
        self.assertEqual(_recent_article_drafts(self.organization), [])

    def test_discard_pr_open_blocked(self):
        article = self._article(publish_status=ArticlePublishStatus.PR_OPEN)
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 409)
        self.assertIn("open GitHub pull request", response.data["detail"])
        self.assertTrue(WrittenArticle.objects.filter(pk=article.pk).exists())

    def test_discard_merged_and_live_blocked(self):
        for status_value in (ArticlePublishStatus.MERGED, ArticlePublishStatus.LIVE):
            article = self._article(slug=f"slug-{status_value}", publish_status=status_value)
            response = self.client.post(self._discard_url(article))
            self.assertEqual(response.status_code, 409)
            self.assertTrue(WrittenArticle.objects.filter(pk=article.pk).exists())

    def test_an_older_article_whose_pull_request_was_closed_goes_and_its_run_stays_history(self):
        article = self._article(
            publish_status=ArticlePublishStatus.PR_CLOSED,
            pr_url="https://github.com/MLAI-AUS-Inc/mlai-au/pull/990",
            source_run_id="run-root",
        )
        run = self._run(
            "run-root",
            result=_delivery_result(
                "meetup-article",
                "AI Meetup Article",
                "ai meetup",
                pr_url="https://github.com/MLAI-AUS-Inc/mlai-au/pull/990",
            ),
            saved_article=None,
        )
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["cancelledRunIds"], [])
        self.mock_remote.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, ContentFactoryRunStatus.COMPLETED)
        self.assertFalse(WrittenArticle.objects.filter(pk=article.pk).exists())

    def test_remote_terminal_409_still_cancels_locally(self):
        self.mock_remote.return_value = REMOTE_TERMINAL_409
        article = self._article(source_run_id="run-root")
        run = self._run("run-root", result=_delivery_result("meetup-article", "AI Meetup Article", "ai meetup"))
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 200)
        run.refresh_from_db()
        self.assertEqual(run.status, ContentFactoryRunStatus.CANCELLED)

    def test_multiple_keywords_reset(self):
        article = self._article()
        first = self._keyword(article, text="ai meetup")
        second = self._keyword(article, text="melbourne ai meetup")
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 200)
        for keyword in (first, second):
            keyword.refresh_from_db()
            self.assertEqual(keyword.status, KeywordStatus.PENDING)
            self.assertIsNone(keyword.written_article)

    def test_fkless_written_keyword_released(self):
        article = self._article()
        orphan = self._keyword(article, text="ai meetup", written_article=None)
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 200)
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, KeywordStatus.PENDING)

    def test_fkless_keyword_kept_when_other_article_covers_it(self):
        article = self._article(slug="first-article")
        self._article(slug="second-article", title="Second Article", keyword="ai meetup")
        orphan = self._keyword(article, text="ai meetup", written_article=None)
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 200)
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, KeywordStatus.WRITTEN)

    def test_article_without_keyword_discards(self):
        article = self._article()
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(WrittenArticle.objects.filter(pk=article.pk).exists())

    def test_second_discard_returns_404(self):
        article = self._article()
        first = self.client.post(self._discard_url(article))
        self.assertEqual(first.status_code, 200)
        second = self.client.post(self._discard_url(article))
        self.assertEqual(second.status_code, 404)

    def test_other_org_article_is_404(self):
        other_org = Organization.objects.create(name="Other", domain="other.example")
        article = WrittenArticle.objects.create(
            organization=other_org,
            title="Foreign",
            slug="foreign",
            category="featured",
            primary_keyword="foreign",
        )
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(WrittenArticle.objects.filter(pk=article.pk).exists())

    def test_bootstrap_fingerprint_changes_after_discard(self):
        article = self._article()
        before = _bootstrap_state_fingerprint(self.organization, self.company, self.config)
        response = self.client.post(self._discard_url(article))
        self.assertEqual(response.status_code, 200)
        after = _bootstrap_state_fingerprint(self.organization, self.company, self.config)
        self.assertNotEqual(before, after)


class SourceRunIdPersistenceTest(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="MLAI", domain="mlai.au")

    def _completed_run(self, run_id, result, workflow="article_generation"):
        return ContentFactoryRun.objects.create(
            run_id=run_id,
            workflow=workflow,
            domain="mlai.au",
            status=ContentFactoryRunStatus.COMPLETED,
            result=result,
        )

    def test_persist_sets_source_run_id_on_create(self):
        run = self._completed_run("run-write", _delivery_result("my-article", "My Article", "my keyword"))
        article = _persist_article_memory_from_run(organization=self.organization, run=run)
        self.assertEqual(article.source_run_id, "run-write")

    def test_serializer_exposes_run_id(self):
        run = self._completed_run("run-write", _delivery_result("my-article", "My Article", "my keyword"))
        article = _persist_article_memory_from_run(organization=self.organization, run=run)
        payload = _serialize_written_article(article)
        self.assertEqual(payload["runId"], "run-write")


class BackfillMigrationTest(TestCase):
    def setUp(self):
        self.migration = importlib.import_module(
            "content_factory.migrations.0017_backfill_writtenarticle_source_run_id"
        )
        self.organization = Organization.objects.create(name="MLAI", domain="mlai.au")

    def test_extract_run_slug_precedence(self):
        extract = self.migration.extract_run_slug
        self.assertEqual(extract({"delivery_package": {"slug": "a"}, "slug": "z"}), "a")
        self.assertEqual(extract({"article_meta": {"slug": "b"}}), "b")
        self.assertEqual(extract({}, {"evidence_summary": {"content_package_slug": "c"}}), "c")
        self.assertEqual(extract({"slug": "d"}), "d")
        self.assertEqual(extract(None), "")
        self.assertEqual(extract({"delivery_package": "not-a-dict"}), "")

    def test_backfill_links_newest_matching_run(self):
        article = WrittenArticle.objects.create(
            organization=self.organization,
            title="My Article",
            slug="my-article",
            category="featured",
            primary_keyword="my keyword",
        )
        ContentFactoryRun.objects.create(
            run_id="run-old",
            workflow="article_generation",
            domain="mlai.au",
            status=ContentFactoryRunStatus.COMPLETED,
            result=_delivery_result("my-article", "My Article", "my keyword"),
        )
        newest = ContentFactoryRun.objects.create(
            run_id="run-new",
            workflow="article_revision",
            domain="mlai.au",
            status=ContentFactoryRunStatus.COMPLETED,
            result=_delivery_result("my-article", "My Article", "my keyword"),
        )
        from django.apps import apps

        self.migration.backfill_source_run_ids(apps, None)
        article.refresh_from_db()
        self.assertEqual(article.source_run_id, newest.run_id)

    def test_backfill_leaves_unmatched_articles_empty(self):
        article = WrittenArticle.objects.create(
            organization=self.organization,
            title="Orphan",
            slug="orphan-article",
            category="featured",
            primary_keyword="orphan",
        )
        from django.apps import apps

        self.migration.backfill_source_run_ids(apps, None)
        article.refresh_from_db()
        self.assertEqual(article.source_run_id, "")


class DraftTopicDedupTest(TestCase):
    """Every attempt at a topic is one job."""

    def setUp(self):
        self.organization = Organization.objects.create(name="MLAI", domain="mlai.au")

    def _run(
        self,
        run_id,
        *,
        status=ContentFactoryRunStatus.COMPLETED,
        result=None,
        run_request=None,
        updated_at=None,
    ):
        run = ContentFactoryRun.objects.create(
            run_id=run_id,
            workflow="article_generation",
            domain="mlai.au",
            status=status,
            result=result if result is not None else {},
            run_request={"saved_article": True, **(run_request or {})},
        )
        if updated_at is not None:
            # auto_now clobbers an assignment made via save(); .update() bypasses it.
            ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=updated_at)
            run.refresh_from_db()
        return run

    def test_same_keyword_attempts_collapse_to_one_card(self):
        now = timezone.now()
        # Oldest: a failed first attempt.
        self._run(
            "run-old",
            status=ContentFactoryRunStatus.FAILED,
            result=_delivery_result("ai-detectors", "how do ai detectors work", "how do ai detectors work"),
            updated_at=now - timedelta(days=2),
        )
        # Middle: a blocked second try that says nothing of run-old.
        self._run(
            "run-mid",
            status=ContentFactoryRunStatus.BLOCKED,
            result=_delivery_result(
                "ai-detectors-2",
                "How Do AI Detectors Work, and When Should You Trust Them?",
                "how do ai detectors work",
            ),
            updated_at=now - timedelta(days=1),
        )
        # Newest: a finished draft that is kept here (different title, same keyword).
        newest = self._run(
            "run-new",
            status=ContentFactoryRunStatus.COMPLETED,
            result=_delivery_result(
                "ai-detectors-3",
                "How Do AI Detectors Work and How Much Can You Trust Them?",
                "how do ai detectors work",
            ),
            updated_at=now,
        )
        store.keep(newest, sample.article())

        drafts = _recent_article_drafts(self.organization)

        self.assertEqual(len(drafts), 1)
        # The most-recent attempt represents the collapsed job.
        self.assertEqual(drafts[0]["runId"], "run-new")
        self.assertEqual(drafts[0]["stageLabel"], "Ready for review")

    def test_distinct_keywords_stay_separate(self):
        now = timezone.now()
        self._run("run-a", result=_delivery_result("topic-a", "Topic A", "topic a"), updated_at=now)
        self._run(
            "run-b",
            result=_delivery_result("topic-b", "Topic B", "topic b"),
            updated_at=now - timedelta(minutes=1),
        )

        drafts = _recent_article_drafts(self.organization)

        self.assertSetEqual({d["runId"] for d in drafts}, {"run-a", "run-b"})

    def test_group_members_spans_two_tries_that_know_nothing_of_each_other(self):
        self._run(
            "run-failed",
            status=ContentFactoryRunStatus.FAILED,
            result=_delivery_result("cofounder", "How to find a technical cofounder", "technical cofounder"),
        )
        second = self._run(
            "run-second",
            status=ContentFactoryRunStatus.RUNNING,
            run_request={"target_keyword": "technical cofounder", "topic": "How to find a technical cofounder"},
        )

        members = _article_draft_group_members(second, self.organization)

        # Deleting the card must cancel BOTH attempts, not just the clicked one.
        self.assertSetEqual({m.run_id for m in members}, {"run-failed", "run-second"})

    def test_a_run_from_before_is_no_card_and_no_member(self):
        result = _delivery_result("cofounder", "How to find a technical cofounder", "technical cofounder")
        self._run("run-from-before", result=result, run_request={"saved_article": None})
        self.assertEqual(_recent_article_drafts(self.organization), [])
        now = self._run("run-now", status=ContentFactoryRunStatus.RUNNING, result=result)
        self.assertEqual([draft["runId"] for draft in _recent_article_drafts(self.organization)], ["run-now"])
        self.assertEqual([m.run_id for m in _article_draft_group_members(now, self.organization)], ["run-now"])

    def test_an_attempt_without_a_keyword_groups_under_the_run_it_came_from(self):
        self._run(
            "run-parent",
            status=ContentFactoryRunStatus.COMPLETED,
            result=_delivery_result("ai-detectors", "How Do AI Detectors Work", "how do ai detectors work"),
        )
        child = self._run(
            "run-child",
            status=ContentFactoryRunStatus.RUNNING,
            result={"source_run_id": "run-parent"},
        )

        members = _article_draft_group_members(child, self.organization)

        self.assertSetEqual({m.run_id for m in members}, {"run-parent", "run-child"})
