"""A large Notion workspace can be indexed and consumed one batch at a time."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from integrations.models import ExternalServiceConnection
from integrations.services.external_connectors import disconnect_external_connection
from organizations.models import Organization
from startup_updates import api_views, receipt_rows
from startup_updates.notion_index import NotionRunIndex
from workflow_runs.models import ContentFactoryRun


class NotionIndexTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Index", domain="notion-index.invalid")
        self.user = get_user_model().objects.create_user(email="owner@index.invalid")
        self.connection = ExternalServiceConnection.objects.create(
            user=self.user, organization=self.org, provider="notion", external_account_id="workspace", access_token="fake",
        )
        self.run = ContentFactoryRun.objects.create(organization=self.org, domain=self.org.domain, run_id="notion-queue",
            workflow="startup_monthly_update", status="running", run_request={
                "input_sources": ["notion"], "source_receipt_storage_version": 2, "source_connection_pins": {"notion": self.connection.pk},
                "target_month": "2026-11-01", "narrative_period": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
            })
        self.factory = APIRequestFactory()

    def call(self, view, *, data=None):
        req = self.factory.get("/", {"limit": 1}) if data is None else self.factory.post("/", data, format="json")
        with patch.object(api_views, "_locked_pipeline_run_context", return_value=(
                 self.run, self.org, SimpleNamespace(user=self.user), None, None)), \
             patch.object(api_views, "_update_run_step"), patch.object(api_views, "_serialize_run", return_value={}):
            return view.as_view(authentication_classes=[], permission_classes=[], throttle_classes=[])(req, run_id=self.run.run_id)

    @staticmethod
    def response(payload, status=200, headers=None):
        result = MagicMock(status_code=status, headers=headers or {})
        result.json.return_value = payload
        return result

    @staticmethod
    def block(identifier, text, *, nested=False):
        return {"id": identifier, "has_children": nested, "type": "paragraph",
                "paragraph": {"rich_text": [{"plain_text": text}]}}

    def test_deep_tree_and_retry_resume_preserve_every_block(self):
        page = {"id": "page", "last_edited_time": "2026-11-11T01:02:03Z"}
        search = self.response({"results": [page], "has_more": False})
        def children(url, **kwargs):
            parent = url.split("/")[-2]
            if parent == "page" and not kwargs["params"].get("start_cursor"):
                return self.response({"results": [self.block("branch-0", "start", nested=True)], "has_more": True, "next_cursor": "continue"})
            if parent == "page" and getattr(children, "attempts", 0) == 0:
                children.attempts = 1
                return self.response({}, 429, {"Retry-After": "13"})
            if parent == "page":
                return self.response({"results": [self.block("sibling", "sibling")], "has_more": False})
            next_depth = int(parent.split("-")[-1]) + 1
            return self.response({"results": [self.block(f"branch-{next_depth}", f"depth {next_depth}", nested=next_depth < 70)], "has_more": False})
        with patch.object(api_views.requests, "post", return_value=search), patch.object(api_views.requests, "get", side_effect=children):
            results = [self.call(api_views.StartupUpdateNotionBackfillView, data={}).data for _ in range(75)]
        self.assertTrue(any(result.get("retry_after_seconds") == 13 for result in results))
        self.assertFalse(results[-1]["has_more"])
        self.assertFalse(results[-1]["index_partial"])
        index = NotionRunIndex(self.run, self.connection)
        texts = [item["cleaned_text"] for item in index.batch("unclassified", 200)]
        self.assertEqual(sorted(texts), sorted(["page", "start\nsibling"] + [f"depth {i}" for i in range(1, 71)]))
        self.run = ContentFactoryRun.objects.create(organization=self.org, domain=self.org.domain, run_id="cached-deep-notion",
            workflow=self.run.workflow, status="running", run_request={k:v for k,v in self.run.run_request.items() if k != "external_context"})
        with patch.object(api_views.requests, "post", return_value=search), patch.object(api_views.requests, "get", side_effect=AssertionError("cache bypass")):
            for _ in range(21):
                result = self.call(api_views.StartupUpdateNotionBackfillView, data={}).data
                if not result["has_more"]:
                    break
        self.assertFalse(result["has_more"])
        cached = NotionRunIndex(self.run, self.connection).batch("unclassified", 200)
        self.assertEqual([item["cleaned_text"] for item in cached], texts)

    def test_inaccessible_children_and_missing_cursors_cannot_look_complete(self):
        search = self.response({"results": [{"id": "page", "last_edited_time": "2026-11-11T01:02:03Z"}], "has_more": False})
        with patch.object(api_views.requests, "post", return_value=search), patch.object(api_views.requests, "get", side_effect=[
            self.response({"results": [], "has_more": True}), self.response({}, 403),
        ]):
            self.assertTrue(self.call(api_views.StartupUpdateNotionBackfillView, data={}).data["has_more"])
            self.assertEqual(self.call(api_views.StartupUpdateNotionBackfillView, data={}).status_code, 400)
            result = self.call(api_views.StartupUpdateNotionBackfillView, data={}).data
            self.assertFalse(result["has_more"])
            self.assertTrue(result["index_partial"])
            self.assertTrue(result["warnings"])
            self.assertTrue(self.call(api_views.StartupUpdateNotionBackfillView, data={}).data["index_partial"])

    def test_search_classification_extraction_resume_and_disconnect(self):
        search = MagicMock(status_code=200)
        pages = [{"id": f"p{i}", "last_edited_time": "2026-11-11T01:02:03Z"} for i in range(3)]
        search.json.side_effect = [
            {"results": pages[:2], "has_more": True, "next_cursor": "next"},
            {"results": pages[1:], "has_more": False},
        ]
        def children(url, **kwargs):
            page_id = url.split("/")[-2]
            return self.response({"results": [self.block(page_id + "-block", ("x" * 17000) + page_id)], "has_more": False})
        with patch.object(api_views.requests, "post", return_value=search) as fetch, \
                patch.object(api_views.requests, "get", side_effect=children) as read_blocks:
            counts = []
            for _ in range(10):
                calls_before = fetch.call_count + read_blocks.call_count
                response = self.call(api_views.StartupUpdateNotionBackfillView, data={})
                self.assertEqual(response.status_code, 200, response.data)
                self.assertLessEqual(fetch.call_count + read_blocks.call_count - calls_before, 1)
                counts.append(response.data["chunks_indexed"])
                if not response.data["has_more"]:
                    break
            self.assertFalse(response.data["has_more"])
            self.assertEqual(counts[-1], 9)
            self.assertEqual(counts, sorted(counts))
            self.assertEqual(self.call(api_views.StartupUpdateNotionBackfillView, data={}).data["chunks_indexed"], 9)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(read_blocks.call_count, 3)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.sync_cursor, {})
        self.assertNotIn("xxxx", str(self.run.run_request))
        for _ in range(9):
            batch = self.call(api_views.StartupUpdateNotionClassificationBatchView).data["pages"]
            self.assertEqual(len(batch), 1)
            item = batch[0]
            self.assertEqual(item["chunk_count"], 3)
            ident = {"notion_page_id": item["notion_page_id"], "notion_chunk_id": item["notion_chunk_id"]}
            classified = self.call(api_views.StartupUpdateNotionClassificationResultsView, data={
                "results": [{**ident, "relevance_label": "update_worthy", "needs_extraction": True}]})
            self.assertEqual(classified.status_code, 200, classified.data)
            extraction = self.call(api_views.StartupUpdateNotionExtractionBatchView).data["pages"]
            self.assertEqual(len(extraction), 1)
            extracted = self.call(api_views.StartupUpdateNotionExtractionResultsView, data={
                "results": [{**ident, "source_fingerprint": extraction[0]["source_fingerprint"], "events": [], "metrics": []}]})
            self.assertEqual(extracted.status_code, 200, extracted.data)
        self.assertFalse(self.call(api_views.StartupUpdateNotionExtractionBatchView).data["pages"])
        self.assertFalse(self.run.result.get("source_evidence"))
        self.assertEqual(sum(1 for _ in receipt_rows.iter_completed_receipts(self.run)), 9)
        self.assertTrue(disconnect_external_connection(self.user, self.connection.pk))
        self.assertFalse(self.run.source_extraction_receipts.filter(provider__startswith="pulse_notion_").exists())

    def test_exact_and_historical_legacy_versions_are_scoped_to_the_connector(self):
        index = NotionRunIndex(self.run, self.connection)
        old = {"notion_page_id": "page", "last_edited_time": "2026-11-15T03:00:00Z", "cleaned_text": "old version"}
        self.connection.sync_cursor = {"reporting_page_versions": {"old": old, "foreign": {**old, "notion_page_id": "foreign"}}}
        self.connection.save(update_fields=["sync_cursor"])
        self.assertEqual(index.version("page", "old"), old)
        page = {"id": "page", "last_edited_time": "2026-12-04T01:00:00Z"}
        period = self.run.run_request["narrative_period"]
        self.assertEqual(index.historical_version(page, period), old)
        new = {**old, "last_edited_time": "2026-11-28T05:00:00Z", "cleaned_text": "later retained version"}
        index.remember_version("page", "new", new)
        self.assertEqual(index.historical_version(page, period), new)
        self.assertIsNone(index.historical_version({**page, "id": "unknown"}, period))
