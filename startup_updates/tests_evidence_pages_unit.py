import base64
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from startup_updates import evidence_pages
from startup_updates.revisions import RevisionConflict


class EvidencePageTests(SimpleTestCase):
    identity = ["working-run", 17, "sha", "source_evidence"]

    def collect(self, values):
        encoded = [json.dumps(value, ensure_ascii=False).encode("utf-8") for value in values]
        ordinal = offset = 0
        fragments = {}
        while True:
            rows = []
            for index, body in enumerate(encoded[ordinal:ordinal + evidence_pages.PAGE_ENTRIES + 1], ordinal):
                start = offset if index == ordinal else 0
                rows.append((index, len(body), body[start:start + evidence_pages.PAGE_BYTES]))
            entries, cursor = evidence_pages._page(rows, self.identity, ordinal, offset)
            self.assertLessEqual(len(entries), evidence_pages.PAGE_ENTRIES)
            self.assertLessEqual(len(JSONRenderer().render({"entries": entries, "nextCursor": cursor})), 64 * 1024)
            for entry in entries:
                accumulated = fragments.setdefault(entry["ordinal"], bytearray())
                self.assertEqual(len(accumulated), entry["offset"])
                accumulated.extend(base64.b64decode(entry["data"]))
                self.assertLessEqual(len(accumulated), entry["length"])
            if cursor is None:
                break
            next_ordinal, next_offset = evidence_pages._position(cursor, self.identity)
            self.assertGreater((next_ordinal, next_offset), (ordinal, offset))
            ordinal, offset = next_ordinal, next_offset
        return [json.loads(value) for value in fragments.values()]

    def test_preserves_unicode_and_order_across_wire_budget(self):
        values = [[str(i), {"body": "🍃" * (i + 32)}] for i in range(100)]
        values.insert(2, ["oversize", {"body": "新" * (4 * 1024 * 1024)}])
        self.assertEqual(self.collect(values), values)

    def test_exact_final_budget_and_empty_result(self):
        body = b"x" * evidence_pages.PAGE_BYTES
        entries, cursor = evidence_pages._page([(0, len(body), body)], self.identity, 0, 0)
        self.assertEqual(base64.b64decode(entries[0]["data"]), body)
        self.assertIsNone(cursor)
        self.assertEqual(self.collect([]), [])

    def test_cursor_is_bound_to_exact_run_snapshot_and_section(self):
        body = b"x" * evidence_pages.PAGE_BYTES
        _, cursor = evidence_pages._page([(0, len(body) + 1, body)], self.identity, 0, 0)
        for index, replacement in enumerate(("different-run", 18, "other-sha", "events")):
            identity = self.identity.copy()
            identity[index] = replacement
            with self.subTest(index=index), self.assertRaises(ValidationError):
                evidence_pages._position(cursor, identity)
        with self.assertRaises(ValidationError):
            evidence_pages._position(cursor + "a", self.identity)


class EvidencePageScopeTests(SimpleTestCase):
    month = "2026-11-01"
    narrative = {
        "start": "2026-11-01T00:00:00+11:00",
        "end": "2026-12-01T00:00:00+11:00",
        "timezone": "Australia/Melbourne",
        "end_exclusive": True,
    }

    def setUp(self):
        self.snapshot = {
            "id": 17,
            "month": date.fromisoformat(self.month),
            "content_hash": "sha",
            "snapshot_period": {"month": self.month},
            "narrative_period": self.narrative,
            "source_period_contract": "calendar_month_v1",
        }
        self.run = SimpleNamespace(
            status="running",
            organization_id=5,
            run_id="test-run",
            result={"_pulse_execution": {"token": 4}},
            run_request={
                "target_month": self.month,
                "draft_months": [self.month],
                "narrative_period": self.narrative,
                "source_period_contract": "calendar_month_v1",
                "evidence_snapshots": {self.month: {"snapshot_id": 17}},
            },
        )
        self.organization = SimpleNamespace(pk=5)

    def get(self, *, token="4", params=None):
        request = SimpleNamespace(
            query_params={"section": "events", **(params or {})},
            headers={"X-Pulse-Execution-Token": token},
        )
        view = evidence_pages.StartupUpdateEvidencePagesView()
        with patch.object(evidence_pages, "_locked_pipeline_run_context",
                          return_value=(self.run, self.organization, None, None, None)):
            return view.get.__wrapped__(view, request, "test-run")

    def test_only_loads_selected_snapshot_for_current_execution(self):
        with (
            patch.object(evidence_pages, "get_object_or_404", return_value=self.snapshot) as snapshots,
            patch.object(evidence_pages, "_sqlite_entries", return_value=[]) as sqlite_fetch,
            patch.object(evidence_pages, "_postgres_entries", return_value=[]) as postgres_fetch,
        ):
            response = self.get()
        self.assertEqual(response.data["snapshotId"], 17)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(snapshots.call_args.kwargs, {"pk": 17, "organization_id": 5})
        self.assertNotIn("payload", snapshots.call_args.args[0].query.values_select)
        page_fetch = postgres_fetch if evidence_pages.connection.vendor == "postgresql" else sqlite_fetch
        page_fetch.assert_called_once_with(self.snapshot, 5, "events", 0, 0)

    def test_stale_or_unclaimed_execution_stops_before_any_snapshot_read(self):
        with patch.object(evidence_pages, "get_object_or_404") as snapshots:
            with self.assertRaises(RevisionConflict):
                self.get(token="3")
            self.run.result.clear()
            with self.assertRaises(RevisionConflict):
                self.get(token=None)
            snapshots.assert_not_called()

    def test_cross_tenant_and_unpinned_reads_are_rejected(self):
        with patch.object(evidence_pages, "get_object_or_404") as snapshots:
            self.organization.pk = 6
            with self.assertRaises(Http404):
                self.get()
            self.organization.pk = 5
            self.run.run_request.pop("evidence_snapshots")
            with self.assertRaises(Http404):
                self.get()
            snapshots.assert_not_called()

    def test_cancelled_run_never_reads_snapshot(self):
        with (
            patch.object(evidence_pages, "get_object_or_404") as snapshots,
            patch.object(evidence_pages, "_reject_if_run_cancelled", return_value=Response(status=409)),
        ):
            self.assertEqual(self.get().status_code, 409)
            snapshots.assert_not_called()
