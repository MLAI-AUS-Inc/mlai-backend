import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework import status
from django.urls import reverse

from content_factory.models import (
    ContentFactoryJob,
    ResearchedKeyword,
    TopicFeedback,
    WebsiteBaselineSnapshot,
    WrittenArticle,
)
from content_factory.portable_drafts import PORTABLE_CONSENT
from organizations.models import Organization
from workflow_runs.models import (
    ContentFactoryRun,
    ContentFactoryRunStep,
)
from roo.models import ChannelFirstPost, PointsAccount
from roo.services import PointsService

User = get_user_model()


class EndpointTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.api_key = "test_api_key"
        os.environ['ROO_API_KEY'] = self.api_key
        os.environ['INTERNAL_API_KEY'] = self.api_key
        from django.conf import settings
        settings.INTERNAL_API_KEY = self.api_key
        settings.ROO_API_KEY = self.api_key
        self.client.credentials(HTTP_X_API_KEY=self.api_key)
        
        # Create a test user
        self.user = User.objects.create_user(email="test@example.com", password="password")

    def test_channel_activity_endpoints(self):
        # Setup: Link user to Slack ID
        self.user.slack_id = "U789"
        self.user.save()

        # 1. Record First Post
        url = reverse('first_post_record')
        data = {"slack_user_id": "U789", "channel_id": "C123"}
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(ChannelFirstPost.objects.filter(slack_user_id="U789", channel_id="C123").exists())
        self.assertTrue(response.data['points_awarded'])

        # 2. Duplicate Check
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

        # 3. Check Status
        url_check = reverse('first_post_check', args=["U789", "C123"])
        response = self.client.get(url_check)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['has_posted'])

    def test_channel_activity_allows_roo_api_key_when_internal_differs(self):
        """
        Roo should be able to call channel activity endpoints even if
        INTERNAL_API_KEY is different from ROO_API_KEY.
        """
        from django.conf import settings

        os.environ['ROO_API_KEY'] = 'roo_only_key'
        os.environ['INTERNAL_API_KEY'] = 'internal_only_key'
        settings.ROO_API_KEY = 'roo_only_key'
        settings.INTERNAL_API_KEY = 'internal_only_key'

        client = APIClient()
        client.credentials(HTTP_X_API_KEY='roo_only_key')

        url_check = reverse('first_post_check', args=["U000", "C000"])
        response = client.get(url_check)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data['has_posted'])

    def test_user_linking_endpoint(self):
        # 1. Link Valid User
        url = reverse('link_slack')
        data = {"slack_id": "U999", "email": "test@example.com"}
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.slack_id, "U999")

        # 2. Invalid User
        data = {"slack_id": "U888", "email": "notfound@example.com"}
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


@override_settings(ROO_API_KEY="test_roo_key", COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test",
                   FOUNDER_TOOLS_URL="https://tools.example.test")
class ContentFactoryCallbackTests(TestCase):
    """What the writer tells us about a run, and what whoever asked for it reads in Slack."""

    def setUp(self):
        self.client = APIClient()
        self.client.credentials(HTTP_X_API_KEY="test_roo_key")
        slack = patch("integrations.services.slack.SlackService.send_dm", return_value=(True, "1.0"))
        self.slack = slack.start()
        self.addCleanup(slack.stop)

    def tell(self, event, job_id, **more):
        response = self.client.post(reverse("content_factory_callback"), {
            "event_type": event, "job_id": job_id, "domain": "mlai.au", "slack_user_id": "U123", **more}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def said(self):
        """The one message since the last look. It is plain: no buttons."""
        self.slack.assert_called_once()
        (recipient, message), buttons = self.slack.call_args
        self.slack.reset_mock()
        self.assertEqual((recipient, buttons), ("U123", {}))
        return message

    def test_topics_that_are_ready_are_kept_and_chosen_in_mlai_chat(self):
        topics = {"selected_keyword": "top pick", "selection_reason": "Most people ask for it",
                  "options": [{"keyword": "option 1", "volume": 1000}, {"keyword": "option 2", "volume": 2000}]}
        self.assertIs(self.tell("topic_selection", "research-1", selection=topics)["awaiting_confirmation"], True)
        job = ContentFactoryJob.objects.get(job_id="research-1")
        self.assertEqual((job.status, job.selected_keyword, job.selection_reason, job.selection_data),
                         ("awaiting_confirmation", "top pick", "Most people ask for it", topics))
        self.assertEqual(self.said(), "Your article topics for *mlai.au* are ready. "
                         "<https://chat.example.test/my-startup/articles|Choose one in MLAI Chat> and we'll write it.")

        # One topic is a choice too. Somebody who doesn't use Slack reads about it in MLAI Chat only.
        self.tell("topic_selection", "research-2", slack_user_id="mlai_user:7", selection={"selected_keyword": "only one"})
        self.assertEqual(ContentFactoryJob.objects.get(job_id="research-2").selection_data["options"],
                         [{"selected_keyword": "only one"}])
        self.slack.assert_not_called()

    def test_an_article_that_is_written_is_read_in_mlai_chat(self):
        self.tell("content_ready", "article-1", title="Cats & <dogs>", article_markdown_path="/tmp/run/article.md")
        self.assertEqual(ContentFactoryJob.objects.get(job_id="article-1").status, "completed")
        self.assertEqual(self.said(), "*Cats &amp; &lt;dogs&gt;* is ready for mlai.au. "
                         "<https://tools.example.test/founder-tools/marketing/runs/article-1|Read it in MLAI Chat>, "
                         "change anything you like and publish it when you want.")

    def test_research_that_failed_says_what_to_do_next(self):
        counted = {"seed_count": 20, "competitor_count": 5, "competitor_candidate_count": 7,
                   "competitor_relevance_rejected_count": 7, "remaining_opportunity_count": 0}
        for code, error, more, words in (
                ("NO_OPPORTUNITIES", "No relevant keywords found after filtering.", {"diagnostics": counted},
                 "⚠️ *Research for mlai.au didn't find viable topics yet*\n\nNo relevant keywords found after filtering.\n\n"
                 "Checked 20 seed keywords and 5 competitors.\nFound 0 seed-derived candidates and 7 competitor candidates.\n"
                 "Filtered out 7 candidates as irrelevant.\n0 viable topics remained."),
                ("VALIDATION_ERROR", "Add a few topics that your customers search for.", {},
                 "❌ *Research failed for mlai.au*\n\nAdd a few topics that your customers search for."),
                ("INTERNAL_ERROR", "list index out of range", {},
                 "❌ *Research failed for mlai.au*\n\nSomething went wrong on our side. You can start the research again.")):
            with self.subTest(code=code):
                self.tell("generation_failed", f"research-{code}", run_id=f"research-{code}", workflow="auto_discovery",
                          error_code=code, error=error, **more)
                self.assertEqual(self.said(), words)
                self.assertEqual(ContentFactoryRun.objects.get(run_id=f"research-{code}").status, "failed")

    def test_an_article_that_stopped_keeps_where_and_why(self):
        """Its founder hears about it only once it is certain that no article comes (founder_articles.unwritten)."""
        ContentFactoryRun.objects.create(
            run_id="article-1", workflow="direct_generate", domain="mlai.au", status="running", current_step="plan_article",
            step_order=["fetch_org_config", "plan_article"], run_request={**PORTABLE_CONSENT, "saved_article": True})
        self.tell("generation_failed", "article-1", run_id="article-1", workflow="direct_generate",
                  failed_step="plan_article", error_code="INTERNAL_ERROR", error="TimeLimitExceeded(5600)")
        run = ContentFactoryRun.objects.get(run_id="article-1")
        self.assertEqual((run.status, run.current_step, run.error), ("failed", "plan_article", "TimeLimitExceeded(5600)"))
        self.assertEqual(ContentFactoryRunStep.objects.get(run=run, step_key="plan_article").status, "failed")
        job = ContentFactoryJob.objects.get(job_id="article-1")
        self.assertEqual((job.status, job.error_message), ("error", "[INTERNAL_ERROR] TimeLimitExceeded(5600)"))
        self.slack.assert_not_called()

    def test_a_failure_that_names_no_work_never_shows_the_writers_own_words(self):
        self.tell("error", "unknown-1", error_message="list index out of range")
        self.assertIn("list index out of range", ContentFactoryJob.objects.get(job_id="unknown-1").error_message)
        self.assertEqual(self.said(), "⚠️ *Roo couldn't finish this for mlai.au.*\n\n"
                         "Our team has been told and will look at it. You don't need to do anything.")

    def test_progress_and_the_messages_of_the_older_setup_change_nothing(self):
        ContentFactoryRun.objects.create(run_id="research-1", workflow="auto_discovery", domain="mlai.au", status="running")
        ContentFactoryJob.objects.create(job_id="research-1", domain="mlai.au", slack_user_id="U123", status="researching")

        def saved():
            return (ContentFactoryRun.objects.filter(run_id="research-1").values().get(),
                    ContentFactoryJob.objects.filter(job_id="research-1").values().get())
        before = saved()
        for event, answer in {
                "discovery_progress": "received", "article_progress": "received", "scan_complete": "ignored",
                "scaffold_complete": "ignored", "article_system_setup_preview_ready": "ignored", "draft_pr_created": "ignored",
                "delivery_mode_required": "ignored", "generation_blocked": "ignored", "auth_required": "ignored"}.items():
            with self.subTest(event=event):
                told = self.tell(event, "research-1", slack_user_id="U-LATE", milestone_key="research_started", milestone_index=1)
                self.assertEqual(told["status"], answer)
                self.assertEqual(saved(), before)
        self.slack.assert_not_called()

    def test_the_numbers_about_a_website_are_kept_once(self):
        organization = Organization.objects.create(name="MLAI", domain="mlai.au")
        numbers = {"collectedAt": "2026-12-24T10:00:00Z", "overallScore": 61, "summary": "Fast and easy to read.",
                   "metrics": {"performance": 61}, "recommendations": ["Add a sitemap"]}
        for _ in range(2):
            told = self.tell("website_baseline_complete", "baseline-1", run_id="baseline-1", domain="www.mlai.au", baseline=numbers)
            self.assertEqual(told["status"], "success")
        run = ContentFactoryRun.objects.get(run_id="baseline-1")
        self.assertEqual((run.workflow, run.status, run.organization), ("website_baseline", "completed", organization))
        kept = WebsiteBaselineSnapshot.objects.get(organization=organization)
        self.assertEqual((kept.run_id, kept.overall_score, kept.summary, kept.metrics, kept.recommendations),
                         ("baseline-1", 61, {"text": "Fast and easy to read."}, {"performance": 61}, ["Add a sitemap"]))
        self.assertEqual(self.tell("website_baseline_complete", "baseline-2", domain="nobody.example", baseline=numbers)["status"],
                         "ignored")
        self.slack.assert_not_called()

    def test_a_nightly_research_gives_back_only_what_it_took(self):
        """Its job alone knows of the payment, and the ledger has the last word."""
        from integrations.services.article_generation import maybe_auto_refund_terminal_failure
        user = User.objects.create_user(email="payer@example.com", slack_id="UPAYER")
        PointsAccount.objects.create(user=user, balance=10)
        job = ContentFactoryJob.objects.create(
            job_id="night-1", domain="mlai.au", slack_user_id="UPAYER", client_request_id="automation-research:1",
            billing_amount=3, billing_status="charged", request_meta={"roo_points_action": "content_island_topic_generation"})

        def give_back():
            answer = maybe_auto_refund_terminal_failure(job, error_code="INTERNAL_ERROR", error_message="No topics")
            job.refresh_from_db()
            user.points_account.refresh_from_db()
            return answer, job.billing_status, user.points_account.balance

        self.assertEqual(give_back(), ((False, 0), "charged", 10))
        PointsService.spend(user=user, delta=3, source="CONTENT_FACTORY", description="Research", created_by_slack_id="UPAYER",
                            idempotency_key="content_factory:topic_generation:charge:automation-research:1",
                            reference_type="CONTENT_FACTORY", reference_id="automation-research:1")
        self.assertEqual(give_back(), ((True, 3), "refunded", 10))
        self.assertEqual(give_back(), ((False, 0), "refunded", 10))


class SEOResearchMemoryTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.api_key = "test_roo_key"
        os.environ['ROO_API_KEY'] = self.api_key
        os.environ['INTERNAL_API_KEY'] = self.api_key
        from django.conf import settings
        settings.ROO_API_KEY = self.api_key
        settings.INTERNAL_API_KEY = self.api_key
        self.client.credentials(HTTP_X_API_KEY=self.api_key)

        self.organization = Organization.objects.create(
            name="MLAI",
            domain="mlai.au",
        )
        self.keyword_a = ResearchedKeyword.objects.create(
            organization=self.organization,
            keyword="ai agents",
            volume=2400,
            difficulty=35,
            opportunity_index=82.0,
            cluster_fingerprint="ai-agents",
        )
        self.keyword_b = ResearchedKeyword.objects.create(
            organization=self.organization,
            keyword="agent workflows",
            volume=1800,
            difficulty=28,
            opportunity_index=74.0,
        )

    def test_research_feedback_updates_memory_fields(self):
        payload = {
            "domain": self.organization.domain,
            "session_id": "00000000-0000-0000-0000-000000000001",
            "shown_keywords": ["ai agents", "agent workflows"],
            "selected_keyword": "ai agents",
            "rejected_keywords": ["agent workflows"],
        }

        response = self.client.post("/api/seo/keywords/research-feedback/", payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.keyword_a.refresh_from_db()
        self.keyword_b.refresh_from_db()

        self.assertEqual(self.keyword_a.times_shown, 1)
        self.assertEqual(self.keyword_a.times_selected, 1)
        self.assertIsNotNone(self.keyword_a.last_shown_at)
        self.assertIsNotNone(self.keyword_a.last_selected_at)

        self.assertEqual(self.keyword_b.times_shown, 1)
        self.assertEqual(self.keyword_b.times_rejected, 1)
        self.assertIsNotNone(self.keyword_b.cooldown_until)

    def test_topic_feedback_persists_lists_and_restores_declines(self):
        payload = {
            "domain": self.organization.domain,
            "session_id": "discovery-selection-1",
            "keyword": "how to calculate equity in a house",
            "feedback_type": "declined",
            "reason_code": "not_appropriate",
            "reason_text": None,
            "decline_scope": "similar",
            "source": "homepage_topic_card",
        }

        response = self.client.post("/api/seo/topic-feedback/", payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["keyword"], "how to calculate equity in a house")
        self.assertTrue(response.data["active"])
        feedback = TopicFeedback.objects.get(organization=self.organization)
        self.assertEqual(feedback.keyword_normalized, "how to calculate equity in a house")

        duplicate = self.client.post(
            "/api/seo/topic-feedback/",
            {**payload, "keyword": "How To Calculate Equity In A House", "reason_code": "off_topic"},
            format='json',
        )
        self.assertEqual(duplicate.status_code, status.HTTP_200_OK)
        self.assertEqual(TopicFeedback.objects.filter(organization=self.organization, restored_at__isnull=True).count(), 1)
        feedback.refresh_from_db()
        self.assertEqual(feedback.reason_code, "off_topic")

        list_response = self.client.get(
            f"/api/seo/topic-feedback/?domain={self.organization.domain}&feedback_type=declined"
        )
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(list_response.data["count"], 1)
        self.assertEqual(list_response.data["feedback"][0]["id"], str(feedback.id))

        restore_response = self.client.post(f"/api/seo/topic-feedback/{feedback.id}/restore/")
        self.assertEqual(restore_response.status_code, status.HTTP_200_OK)
        feedback.refresh_from_db()
        self.assertIsNotNone(feedback.restored_at)

        active_response = self.client.get(f"/api/seo/topic-feedback/?domain={self.organization.domain}")
        self.assertEqual(active_response.status_code, status.HTTP_200_OK)
        self.assertEqual(active_response.data["count"], 0)

    def test_seo_written_article_create_updates_existing_slug_instead_of_raising(self):
        article = WrittenArticle.objects.create(
            organization=self.organization,
            title="Original title",
            slug="how-to-find-a-technical-cofounder",
            category="featured",
            primary_keyword="technical cofounder",
        )

        response = self.client.post(
            reverse('seo_article_create'),
            {
                "domain": "mlai.au",
                "title": "Updated title",
                "slug": "how-to-find-a-technical-cofounder",
                "category": "news",
                "primary_keyword": "technical cofounder checklist",
                "article_url": "https://mlai.au/articles/how-to-find-a-technical-cofounder",
                "pr_url": "https://github.com/example/repo/pull/12",
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "updated")
        self.assertEqual(WrittenArticle.objects.filter(organization=self.organization, slug=article.slug).count(), 1)
        article.refresh_from_db()
        self.assertEqual(article.title, "Updated title")
        self.assertEqual(article.category, "news")
        self.assertEqual(article.primary_keyword, "technical cofounder checklist")
        self.assertEqual(article.article_url, "https://mlai.au/articles/how-to-find-a-technical-cofounder")
        self.assertEqual(article.pr_url, "https://github.com/example/repo/pull/12")

    def test_seo_written_article_list_returns_written_article_records(self):
        WrittenArticle.objects.create(
            organization=self.organization,
            title="What Is Artificial Intelligence With Example",
            slug="what-is-artificial-intelligence-with-example",
            category="featured",
            primary_keyword="what is artificial intelligence with example",
            article_url="https://mlai.au/articles/what-is-artificial-intelligence-with-example",
        )

        response = self.client.get("/api/seo/articles/?domain=mlai.au")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["articles"][0]["primary_keyword"], "what is artificial intelligence with example")
        self.assertEqual(response.data["articles"][0]["title"], "What Is Artificial Intelligence With Example")

    def test_keyword_list_supports_offset(self):
        response = self.client.get(
            f"/api/seo/keywords/?domain={self.organization.domain}&limit=1&offset=1"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["keywords"]), 1)
