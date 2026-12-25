from django.test import TestCase

from content_factory.models import KeywordStatus, OrganizationContentConfig, ResearchedKeyword
from content_factory.vibe_marketing_views import (
    _article_selection_conflicts,
    _is_custom_topic_run,
    _resolve_topic_selection_candidate,
    _stored_keyword_topic_candidates,
    _topic_candidates_from_runs,
    _topic_selection_candidate_pool,
)
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus


class VibeMarketingTopicSelectionTest(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(domain="mlai.au", name="MLAI")
        self.config = OrganizationContentConfig.objects.create(
            organization=self.organization,
            github_repo="MLAI-AUS-Inc/mlai-au",
        )
        ContentFactoryRun.objects.create(
            run_id="run-discovery-topics",
            workflow="auto_discovery",
            domain="mlai.au",
            status=ContentFactoryRunStatus.COMPLETED,
            result={
                "topic_candidates": [
                    {
                        "id": "2",
                        "keyword": "tech central sydney",
                        "title": "Tech Central Sydney",
                        "source_run_id": "run-discovery-topics",
                        "opportunityScore": 1000,
                    },
                    {
                        "id": "2",
                        "keyword": "how do ai detectors work",
                        "title": "How Do AI Detectors Work",
                        "source_run_id": "run-discovery-topics",
                        "opportunityScore": 900,
                    },
                ]
            },
        )

    def test_only_current_unconsumed_founder_discovery_projects_a_saved_selection(self):
        from .discovery_handoff import pending_discovery, selection_request_id
        source = ContentFactoryRun.objects.create(organization=self.organization, domain=self.organization.domain,
            run_id="manual-discovery", workflow="auto_discovery", status="awaiting_confirmation",
            result={"selection": {"options": [{"keyword": "a selectable topic", "title": "A selectable topic", "opportunityScore": 900}]}})
        expected = selection_request_id(source.organization_id, source.run_id)
        pending = pending_discovery(self.config)
        self.assertEqual(selection_request_id(pending.organization_id, pending.run_id), expected)
        # "direct_generate" is what the worker calls an article once it has started on it.
        for workflow in ("confirmed_topic", "article_generation", "direct_generate"):
            with self.subTest(workflow=workflow):
                child = ContentFactoryRun.objects.create(organization=self.organization, workflow=workflow,
                    run_id="child-" + workflow, status="queued", run_request={"source_run_id": source.run_id})
                self.assertIsNone(pending_discovery(self.config))
                child.delete()
        ContentFactoryRun.objects.create(organization=self.organization, domain=self.organization.domain,
            run_id="later-discovery", workflow="auto_discovery", status="awaiting_confirmation", result={})
        self.assertIsNone(pending_discovery(self.config))

    def test_a_choice_sent_twice_finds_the_article_it_started(self):
        from core.actor_ids import preferred_actor_id_for_user
        from django.contrib.auth import get_user_model
        from .discovery_handoff import previously_started_article
        founder = get_user_model().objects.create_user(email="choice@example.test")
        for workflow in ("article_generation", "direct_generate"):
            with self.subTest(workflow=workflow):
                article = ContentFactoryRun.objects.create(organization=self.organization, workflow=workflow,
                    run_id="chosen-" + workflow, status="running", slack_user_id=preferred_actor_id_for_user(founder),
                    run_request={"source_run_id": "research", "client_request_id": "press", "topic_candidate_id": "topic:1"})
                self.assertEqual(previously_started_article(self.config, "research", "topic:1", "press", founder).run_id, article.run_id)
                self.assertIsNone(previously_started_article(self.config, "research", "topic:2", "press", founder))
                article.delete()

    def test_canonical_candidate_id_resolves_clicked_ai_detectors_topic(self):
        candidates = _topic_selection_candidate_pool(self.organization, self.config)
        ai_candidate = next(candidate for candidate in candidates if candidate["keyword"] == "how do ai detectors work")

        resolved = _resolve_topic_selection_candidate(self.organization, self.config, ai_candidate["id"])

        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["keyword"], "how do ai detectors work")
        self.assertEqual(resolved["title"], "How Do AI Detectors Work")

    def test_duplicate_raw_candidate_id_fails_closed(self):
        resolved = _resolve_topic_selection_candidate(self.organization, self.config, "2")

        self.assertIsNone(resolved)

    def test_stored_keyword_canonical_candidate_id_resolves(self):
        keyword = ResearchedKeyword.objects.create(
            organization=self.organization,
            keyword="doctor jobs sydney",
            volume=120,
            difficulty=0,
            opportunity_index=900,
            status=KeywordStatus.PENDING,
        )
        candidates = _topic_selection_candidate_pool(self.organization, self.config)
        stored_candidate = next(candidate for candidate in candidates if candidate["keyword"] == "doctor jobs sydney")

        self.assertEqual(stored_candidate["id"], f"topic:keyword{keyword.id}:doctor-jobs-sydney")
        resolved = _resolve_topic_selection_candidate(self.organization, self.config, stored_candidate["id"])

        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["keyword"], "doctor jobs sydney")

    def test_search_words_that_nobody_chose_or_researched_are_no_topic(self):
        """An article leaves the words that its writer chose for it. They are free again once it is deleted."""
        for keyword, known in (("how to train a team", {}), ("ai for small clinics", {"times_selected": 1}),
                               ("clinic rosters", {"difficulty_source": "missing"})):
            ResearchedKeyword.objects.create(organization=self.organization, keyword=keyword, keyword_normalized=keyword, **known)
        listed = {topic["keyword"]: (topic["volume"], topic["opportunityScore"])
                  for topic in _stored_keyword_topic_candidates(self.organization)}
        # A founder's own idea is there again, without numbers that nobody measured. A research may well find none.
        self.assertEqual(listed, {"ai for small clinics": (None, None), "clinic rosters": (0, 0.0)})

    def test_frontend_hyphenated_stored_keyword_candidate_id_resolves_from_submission(self):
        keyword = ResearchedKeyword.objects.create(
            organization=self.organization,
            keyword="doctor jobs sydney",
            volume=120,
            difficulty=0,
            opportunity_index=900,
            status=KeywordStatus.PENDING,
        )
        legacy_frontend_id = f"topic:keyword-{keyword.id}:doctor-jobs-sydney"

        resolved = _resolve_topic_selection_candidate(
            self.organization,
            self.config,
            legacy_frontend_id,
            submitted={
                "selected_title": "doctor jobs sydney",
                "target_keyword": "doctor jobs sydney",
            },
        )

        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["id"], f"topic:keyword{keyword.id}:doctor-jobs-sydney")
        self.assertEqual(resolved["keyword"], "doctor jobs sydney")

    def test_stale_client_keyword_conflicts_with_resolved_candidate(self):
        candidates = _topic_selection_candidate_pool(self.organization, self.config)
        ai_candidate = next(candidate for candidate in candidates if candidate["keyword"] == "how do ai detectors work")

        conflicts = _article_selection_conflicts(
            submitted={
                "topic": "Tech Central Sydney",
                "selected_title": "Tech Central Sydney",
                "custom_title": "Tech Central Sydney",
                "target_keyword": "tech central sydney",
                "source_run_id": ai_candidate["sourceRunId"],
            },
            resolved={
                "topic": ai_candidate["title"],
                "selected_title": ai_candidate["title"],
                "custom_title": ai_candidate["title"],
                "target_keyword": ai_candidate["keyword"],
                "source_run_id": ai_candidate["sourceRunId"],
            },
        )

        self.assertIn("target_keyword", conflicts)
        self.assertEqual(conflicts["target_keyword"]["resolved"], "how do ai detectors work")

    def test_a_stored_topic_stays_the_same_topic_when_a_research_writes_its_title(self):
        seen = {"topic": "Doctor jobs sydney", "selected_title": "Doctor jobs sydney", "custom_title": "",
                "target_keyword": "doctor jobs sydney", "source_run_id": ""}
        title = "How doctors find their next job in Sydney"
        now = {"topic": title, "selected_title": title, "custom_title": title,
               "target_keyword": "doctor jobs sydney", "source_run_id": ""}

        self.assertEqual(_article_selection_conflicts(submitted=seen, resolved=now, stored=True), {})
        # The topic of one research keeps the title it was offered with.
        self.assertEqual(set(_article_selection_conflicts(submitted=seen, resolved=now)), {"topic", "selected_title"})
        # Another topic under the id of this one is still refused.
        other = {**seen, "target_keyword": "nurse jobs sydney"}
        self.assertEqual(set(_article_selection_conflicts(submitted=other, resolved=now, stored=True)),
                         {"topic", "selected_title", "target_keyword"})


class CustomTopicResearchFallbackTest(TestCase):
    """When a user runs custom-idea research and every result falls below the
    dashboard quality bar, the single strongest candidate is still surfaced so the
    idea always yields a result (instead of an empty list)."""

    WEAK_CANDIDATES = [
        {"keyword": "obscure idea a", "title": "Obscure Idea A", "difficulty": 90, "volume": 5, "opportunityScore": 10},
        {"keyword": "obscure idea b", "title": "Obscure Idea B", "difficulty": 80, "volume": 10, "opportunityScore": 40},
    ]

    def _make_run(self, run_id, run_request):
        return ContentFactoryRun.objects.create(
            run_id=run_id,
            workflow="auto_discovery",
            domain="mlai.au",
            status=ContentFactoryRunStatus.AWAITING_CONFIRMATION,
            run_request=run_request,
            result={"topic_candidates": list(self.WEAK_CANDIDATES)},
        )

    def test_is_custom_topic_run_detects_free_form_idea(self):
        custom = self._make_run("run-custom", {"custom_topic_title": "obscure idea"})
        island = self._make_run("run-island", {"content_island_slug": "ai-community", "content_island_name": "AI"})
        daily = self._make_run("run-daily", {})
        self.assertTrue(_is_custom_topic_run(custom))
        self.assertFalse(_is_custom_topic_run(island))
        self.assertFalse(_is_custom_topic_run(daily))

    def test_custom_run_keeps_single_best_when_all_below_quality_bar(self):
        run = self._make_run("run-custom-weak", {"custom_topic_title": "obscure idea"})
        candidates = _topic_candidates_from_runs([run])
        self.assertEqual(len(candidates), 1)
        # Best by sort key: highest opportunityScore (40 > 10).
        self.assertEqual(candidates[0]["keyword"], "obscure idea b")

    def test_non_custom_run_still_drops_all_below_quality_bar(self):
        run = self._make_run("run-island-weak", {"content_island_slug": "ai-community", "content_island_name": "AI"})
        self.assertEqual(_topic_candidates_from_runs([run]), [])
