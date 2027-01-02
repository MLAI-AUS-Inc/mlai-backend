"""Which topic of a research can be written, and when a topic is free again. No database."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


class DiscoveryTopicSelectionTests(TestCase):
    """A reviewed source run survives keyword deduplication without bypassing availability."""

    def resolve(self, *, declined=False, keyword_status=None, source_exists=True, requested_source="fresh-discovery", request=None):
        from contextlib import ExitStack
        from content_factory import vibe_marketing_views as views

        organization = SimpleNamespace(pk=7, domain="fixture.example")
        source = SimpleNamespace(
            run_id="fresh-discovery", workflow="auto_discovery", status="awaiting_confirmation",
            run_request=request or {}, result={"topic_candidates": [{
                "id": "0", "keyword": "team workflows", "title": "A fresh workflow guide",
                "volume": 1000, "difficulty": 10, "difficulty_source": "dataforseo_labs",
                "opportunityScore": 100,
            }]},
        )
        keyword = SimpleNamespace(status=keyword_status, written_article_id=None, written_article=None, cooldown_until=None) if keyword_status else None
        memory = {"keywords": {"team workflows": keyword} if keyword else {},
                  "written_by_keyword": {}, "written_by_slug": {}}
        with ExitStack() as stack:
            query = stack.enter_context(patch.object(views.ContentFactoryRun.objects, "filter"))
            query.return_value.first.return_value = source if source_exists else None
            pool = stack.enter_context(patch.object(views, "_topic_selection_candidate_pool", side_effect=AssertionError("Historical keyword merge replaced the reviewed run")))
            stack.enter_context(patch.object(views, "list_topic_feedback", return_value=[SimpleNamespace(keyword="team workflows")] if declined else []))
            stack.enter_context(patch.object(views, "_written_topic_memory", return_value=memory))
            stack.enter_context(patch.object(views, "build_topic_coverage_memory", return_value={}))
            stack.enter_context(patch.object(views, "match_covered_topic", return_value=None))
            result = views._resolve_topic_selection_candidate(
                organization, SimpleNamespace(), f"topic:run:{requested_source}:team-workflows",
                submitted={"source_run_id": "fresh-discovery", "target_keyword": "team workflows",
                           "selected_title": "A fresh workflow guide"},
            )
            pool.assert_not_called()
            if requested_source == "fresh-discovery":
                query.assert_called_once_with(
                    organization=organization, domain=organization.domain, run_id="fresh-discovery",
                    workflow__in=views.DISCOVERY_WORKFLOWS, status__in=views.DISCOVERY_TOPIC_CANDIDATE_STATUSES,
                )
            else:
                query.assert_not_called()
            return result

    def test_fresh_reviewed_title_and_source_survive_historical_keyword_merge(self):
        selected = self.resolve()
        self.assertIsNotNone(selected)
        self.assertEqual(selected["id"], "topic:run:fresh-discovery:team-workflows")
        self.assertEqual(selected["sourceRunId"], "fresh-discovery")
        self.assertEqual(selected["title"], "A fresh workflow guide")

    def test_declined_topic_remains_unavailable(self):
        self.assertIsNone(self.resolve(declined=True))

    def test_active_or_written_keyword_remains_unavailable(self):
        for state in ("in_progress", "written"):
            with self.subTest(state=state):
                self.assertIsNone(self.resolve(keyword_status=state))

    def test_an_earlier_skip_counts_only_in_research_that_nobody_asked_for(self):
        self.assertIsNotNone(self.resolve(keyword_status="skipped"))
        self.assertIsNone(self.resolve(keyword_status="skipped", request={"client_request_id": "automation-research:1"}))

    def test_missing_or_other_tenant_source_cannot_fall_back_to_historical_topic(self):
        self.assertIsNone(self.resolve(source_exists=False))

    def test_requested_source_must_match_reviewed_source(self):
        self.assertIsNone(self.resolve(requested_source="another-discovery"))


class FailedArticleKeywordReleaseTests(TestCase):
    def run_record(self, **changes):
        return SimpleNamespace(**{
            "pk": 1, "organization_id": 7, "workflow": "article_generation", "status": "failed",
            "domain": "publisher.example",
            "resume_available": False, "run_request": {"target_keyword": "team workflows"},
            "result": {"failure": {"code": "EDITORIAL_REJECTED"}}, "acceptance_summary": {},
            "steps": SimpleNamespace(all=lambda: []),
            **changes,
        })

    def release(self, *, run=None, siblings=(), written=False):
        from content_factory import vibe_marketing_views as views
        organization = SimpleNamespace(pk=7, domain="publisher.example")
        keyword = SimpleNamespace(status="in_progress", written_article_id=9 if written else None, save=Mock())
        with patch.object(views.transaction, "atomic", side_effect=lambda: nullcontext()), \
                patch.object(views.ResearchedKeyword.objects, "select_for_update") as keywords, \
                patch.object(views.ContentFactoryRun.objects, "filter") as runs:
            keywords.return_value.filter.return_value.first.return_value = keyword
            runs.return_value.exclude.return_value.exclude.return_value = siblings
            released = views._release_failed_article_keyword(organization, run or self.run_record())
            if released is not None:
                keywords.return_value.filter.assert_called_once_with(
                    organization=organization, keyword_normalized="team workflows", status="in_progress",
                )
                runs.assert_called_once_with(domain=organization.domain, workflow__in=views.ARTICLE_WORKFLOWS,
                                             run_request__saved_article=True)
        return released, keyword

    def test_terminal_undelivered_failure_frees_topic_for_a_reviewed_attempt(self):
        released, keyword = self.release()
        self.assertIs(released, keyword)
        self.assertEqual(keyword.status, "pending")
        keyword.save.assert_called_once_with(update_fields=["status", "status_changed_at"])

    def test_active_resumable_or_delivered_run_keeps_its_topic(self):
        for changes in ({"status": "running"}, {"resume_available": True},
                        {"result": {"markdown": "Saved draft"}},
                        {"acceptance_summary": {"content_packaged": True}}, {"workflow": "auto_discovery"}):
            with self.subTest(changes=changes):
                released, keyword = self.release(run=self.run_record(**changes))
                self.assertIsNone(released)
                keyword.save.assert_not_called()

    def test_late_failure_cannot_release_another_active_or_reviewable_claim(self):
        for changes in ({"status": "queued"}, {"resume_available": True},
                        {"result": {"markdown": "Saved copy"}}, {"status": "approval_required"}):
            with self.subTest(changes=changes):
                released, keyword = self.release(siblings=[self.run_record(pk=2, **changes)])
                self.assertIsNone(released)
                keyword.save.assert_not_called()

    def test_written_keyword_stays_reserved(self):
        released, keyword = self.release(written=True)
        self.assertIsNone(released)
        keyword.save.assert_not_called()

    def test_unrelated_and_terminal_siblings_do_not_hold_failed_topic(self):
        siblings = [self.run_record(pk=2), self.run_record(pk=3, status="running",
                    run_request={"target_keyword": "another topic"})]
        self.assertIsNotNone(self.release(siblings=siblings)[0])

    def test_another_tenant_cannot_hold_this_tenant_topic(self):
        self.assertIsNotNone(self.release(siblings=[self.run_record(pk=2, organization_id=8, status="running")])[0])

    def test_wrong_tenant_or_domain_failure_cannot_release_a_topic(self):
        for changes in ({"organization_id": 8}, {"domain": "another.example"}):
            self.assertIsNone(self.release(run=self.run_record(**changes))[0])
