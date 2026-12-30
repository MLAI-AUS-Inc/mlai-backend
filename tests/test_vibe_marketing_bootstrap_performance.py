"""Database-free regression checks for Vibe Marketing bootstrap work reuse."""

from contextlib import ExitStack
from datetime import datetime, timezone
from difflib import SequenceMatcher
from types import SimpleNamespace
from unittest.mock import Mock, patch

import django
from django.apps import apps
from django.test import SimpleTestCase

if not apps.ready:
    django.setup()

from content_factory import topic_coverage, vibe_marketing_views as views


class VibeMarketingBootstrapPerformanceTests(SimpleTestCase):
    def test_one_candidate_pass_and_one_serialization_of_each_run(self):
        organization = SimpleNamespace(
            id=1, name="Example", domain="example.test", company_linkedin_url="",
            competitors=[], seed_keywords=[],
        )
        company = SimpleNamespace(
            id=2, name="Example", domain="example.test", location="", abn="", avatar_url="", organization_id=None,
        )
        context = SimpleNamespace(
            organization=organization, company=company,
            profile=SimpleNamespace(user=SimpleNamespace(id=3, pk=3)),
        )
        config = SimpleNamespace(
            pillar_strategy={}, brand_name="", company_context="", github_repo="", article_delivery_mode="",
            daily_discovery_priority="", default_timezone="UTC", authors=[], default_author_id=None,
        )
        runs = [SimpleNamespace(run_id="first"), SimpleNamespace(run_id="second")]
        stubs = {
            "_latest_runs_for_org": runs,
            "_recent_discovery_topic_runs_for_org": runs,
            "list_topic_feedback": [],
            "_researched_titles": {},
            "_words_without_titles_yet": set(),
            "build_topic_coverage_memory": {},
            "_written_topic_memory": {},
            "_topic_candidates_from_runs": [{"keyword": "example"}],
            "_canonicalize_topic_candidate_ids": lambda items, namespace: items,
            "_topic_pillars_for_bootstrap": [],
            "_canonicalize_topic_pillars": [],
            "_island_graph_for_bootstrap": None,
            "_serialize_run": lambda run, **kwargs: run.run_id,
            "_daily_research_check": {"enabled": False},
            "_serialize_startup_profile": {},
            "_article_improvements_payload": {},
            "_latest_baseline_snapshot": None,
            "_serialize_baseline_snapshot": {},
            "_article_capabilities_for_context": {},
            "normalize_authors": [],
            "_recent_article_drafts": [],
            "_recent_written_topics": [],
            "_article_generation_history_exists": False,
        }
        with ExitStack() as stack:
            stack.enter_context(patch("content_factory.no_website_capabilities.apply_no_website_capabilities",
                side_effect=lambda capabilities, **kwargs: capabilities))
            calls = {name: stack.enter_context(patch.object(views, name,
                Mock(side_effect=value) if callable(value) else Mock(return_value=value))) for name, value in stubs.items()}
            payload = views._compute_bootstrap_payload(context, view="summary", config=config)
            self.assertEqual(payload["latestRuns"], ["first", "second"])
            self.assertEqual(payload["topicCandidates"], [{"keyword": "example"}])
            for name in ("_latest_runs_for_org", "_topic_candidates_from_runs", "_topic_pillars_for_bootstrap"):
                calls[name].assert_called_once()
            self.assertEqual([call.args[0] for call in calls["_serialize_run"].call_args_list], runs)
            # The cards of the drafts are made of the runs that were read already, and so is an answer that is given them.
            self.assertIs(calls["_recent_article_drafts"].call_args.kwargs["loaded_runs"], runs)
            views._compute_bootstrap_payload(context, view="summary", config=config, latest_runs=runs)
            calls["_latest_runs_for_org"].assert_called_once()

    def test_topic_coverage_snapshot_reuses_positive_and_negative_matches(self):
        record = topic_coverage._record_for_text(
            text="AI assistant for small business",
            source="written_article",
            reason="written_article",
        )
        memory = {
            "records": [record],
            "exact": {record.normalized: record},
            "slugs": {record.slug: record},
            "_match_cache": {},
        }
        with patch.object(
            topic_coverage, "_close_topic_match", wraps=topic_coverage._close_topic_match
        ) as compare:
            first = topic_coverage.match_covered_topic(
                keyword="small business AI assistant", memory=memory
            )
            repeated = topic_coverage.match_covered_topic(
                keyword="Small-business artificial intelligence assistant", memory=memory
            )
            self.assertEqual(compare.call_count, 1)
            self.assertEqual(first.match_type, "lexical_variant")
            self.assertIs(first.record, repeated.record)
            self.assertIsNot(first, repeated)

            self.assertIsNone(topic_coverage.match_covered_topic(keyword="unrelated topic", memory=memory))
            comparisons_after_miss = compare.call_count
            self.assertIsNone(topic_coverage.match_covered_topic(keyword="Unrelated-topic", memory=memory))
            self.assertEqual(compare.call_count, comparisons_after_miss)

        other_memory = {"records": [], "exact": {}, "slugs": {}, "_match_cache": {}}
        self.assertIsNone(topic_coverage.match_covered_topic(
            keyword="small business AI assistant", memory=other_memory
        ))

    def test_lexical_upper_bounds_skip_full_ratio_without_losing_close_variants(self):
        class CountingMatcher(SequenceMatcher):
            ratio_calls = 0

            def ratio(self):
                type(self).ratio_calls += 1
                return super().ratio()

        cases = (
            ("alpha beta gamma", "alpha beta delta epsilon zeta eta theta iota kappa", False),
            ("alpha beta delta gamma", "alpha beta zeta theta", False),
            ("business automation workflow", "business automation workflows", True),
        )
        with patch.object(topic_coverage, "SequenceMatcher", CountingMatcher):
            for candidate, existing, expected_match in cases:
                with self.subTest(candidate=candidate):
                    CountingMatcher.ratio_calls = 0
                    record = topic_coverage._record_for_text(
                        text=existing, source="written_article", reason="written_article"
                    )
                    match = topic_coverage._close_topic_match(
                        candidate, topic_coverage.topic_content_tokens(candidate), record
                    )
                    if expected_match:
                        self.assertGreaterEqual(match, 0.9)
                        self.assertEqual(CountingMatcher.ratio_calls, 1)
                    else:
                        self.assertIsNone(match)
                        self.assertEqual(CountingMatcher.ratio_calls, 0)

            near_record = topic_coverage._record_for_text(
                text="business automation workflows",
                source="written_article", reason="written_article",
            )
            memory = {
                "records": [near_record],
                "exact": {near_record.normalized: near_record},
                "slugs": {near_record.slug: near_record},
            }
            covered = topic_coverage.match_covered_topic(
                keyword="business automation workflow", memory=memory
            )
            self.assertEqual(covered.match_type, "lexical_variant")
            self.assertIs(covered.record, near_record)

    def test_precomputed_coverage_result_avoids_repeating_topic_match(self):
        keyword = SimpleNamespace(
            keyword="small business AI assistant", status="pending",
            written_article_id=None, cooldown_until=None,
        )
        with patch.object(views, "match_covered_topic", side_effect=AssertionError("repeated")):
            self.assertFalse(views._keyword_is_available_for_topic_picker(
                keyword, coverage_memory={"records": []}, coverage_match=object()
            ))
            self.assertTrue(views._keyword_is_available_for_topic_picker(
                keyword, coverage_memory={"records": []}, coverage_match=None
            ))
        with patch.object(views, "match_covered_topic", return_value=None) as matcher:
            self.assertTrue(views._keyword_is_available_for_topic_picker(
                keyword, coverage_memory={"records": []}
            ))
            matcher.assert_called_once()

    def test_island_regions_serialize_from_one_joined_node_query(self):
        from content_factory.models import ContentIsland, ContentIslandRegion
        region = ContentIslandRegion(id='00000000-0000-0000-0000-000000000001',
            organization_id=1, slug='ai-coding', name='AI coding', color_key='blue')
        islands = [ContentIsland(organization_id=1, region=region, slug=f'coding-{index}',
            name=f'Coding {index}', pillar_keyword='ai coding', opportunity_score=100 - index,
            status='visible', updated_at=datetime.now(timezone.utc)) for index in range(40)]
        rows = Mock()
        rows.select_related.return_value.order_by.return_value = islands
        emerging = Mock()
        emerging.count.return_value = 0
        edges = Mock()
        edges.select_related.return_value.order_by.return_value = []
        with patch.object(views, '_content_islands_enabled', return_value=True), \
                patch.object(views.ContentIsland.objects, 'filter', side_effect=[rows, emerging]) as node_query, \
                patch.object(views.ContentIslandEdge.objects, 'filter', return_value=edges):
            graph = views._island_graph_for_bootstrap(SimpleNamespace(pk=1), [])
        rows.select_related.assert_called_once_with('region')
        self.assertEqual(node_query.call_count, 2)
        self.assertEqual(len(graph['regions']), 1)
        self.assertEqual(graph['regions'][0]['islandSlugs'], [island.slug for island in islands])
        self.assertEqual(graph['regions'][0]['name'], 'AI coding')
        self.assertTrue(all(node['regionSlug'] == 'ai-coding' for node in graph['nodes']))
        self.assertNotIn('centroid_embedding', str(graph))
