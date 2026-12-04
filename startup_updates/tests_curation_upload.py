"""Candidate pages preserve the legacy founder review and timeline contracts."""

import base64
import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse

from startup_updates.curation_upload import EMPTY_CHAIN, PAGE_BYTES, PROVIDER
from startup_updates.models import (
    SourceExtractionReceipt,
    StartupEvent,
    StartupMetricObservation,
)
from startup_updates.services import build_timeline_payload
from startup_updates import tests_work_units


@override_settings(MLAI_API_KEY="test-work-units")
class CurationUploadTests(TestCase):
    setUp = tests_work_units.PulseWorkUnitTests.setUp
    create_run = tests_work_units.PulseWorkUnitTests.create_run
    url_for = tests_work_units.PulseWorkUnitTests.url_for

    def url_named(self, name):
        return reverse("startup_updates_" + name, args=[self.run.run_id])

    def plan(self, rows):
        payload = b"".join(
            json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            for row in rows
        )
        pages = [
            payload[i : i + PAGE_BYTES] for i in range(0, len(payload), PAGE_BYTES)
        ]
        digest = EMPTY_CHAIN
        for page in pages:
            digest = hashlib.sha256(digest + page).digest()
        plan = digest.hex()
        return (
            [
                {"plan": plan, "page": i, "data": base64.b64encode(page).decode()}
                for i, page in enumerate(pages)
            ],
            {"plan": plan, "pages": len(pages), "count": len(rows)},
        )

    def post_page(self, data):
        return self.api.post(
            self.url_named("curation_results"),
            data,
            format="json",
            HTTP_X_PULSE_CURATION_UPLOAD="v1",
        )

    def test_interrupted_upload_replays_and_preserves_founder_decisions(self):
        rows = [
            {
                "event_id": 11,
                "include_decision": "include",
                "include_score": 0.9,
                "evidence_quality_score": 0.5,
                "target_audiences": ["private"],
                "sensitivity_risk_score": 0.95,
                "why": "再開" * PAGE_BYTES,
            },
            {"metric_id": 9, "include_decision": "maybe", "founder_status": "approved"},
            {"event_id": 12, "include_decision": "background"},
            {"metric_id": 10, "include_decision": "exclude"},
        ]
        pages, commit = self.plan(rows)
        self.assertGreater(len(pages), 3)
        self.assertEqual(self.post_page(pages[1]).status_code, 409)
        self.assertEqual(self.post_page(pages[0]).data, {"page": 0})
        self.assertEqual(self.post_page(pages[0]).data, {"page": 0})
        self.assertEqual(self.post_page({**pages[0], "data": "eA=="}).status_code, 409)
        self.assertEqual(self.post_page(commit).status_code, 409)
        self.assertEqual(
            self.api.get(self.url_named("review_candidates")).data["candidates"], []
        )
        for page in pages[1:]:
            self.assertEqual(self.post_page(page).data, {"page": page["page"]})
        origins = list(
            SourceExtractionReceipt.objects.filter(run=self.run, provider=PROVIDER)
            .order_by("fingerprint")
            .values_list("output", flat=True)
        )
        self.assertEqual(
            [pk for page in origins for pk in page.get("evidence_event_ids", [])],
            [11, 12],
        )
        self.assertEqual(
            [pk for page in origins for pk in page.get("evidence_metric_ids", [])],
            [9, 10],
        )
        self.assertEqual(self.post_page({**commit, "count": 2}).status_code, 409)
        self.assertEqual(self.post_page(commit).data, {"candidate_count": len(rows)})
        self.assertEqual(
            self.api.get(self.url_named("review_candidates")).data["candidates"], rows
        )
        approval = self.api.post(
            self.url_named("founder_review_auto_approve"),
            {},
            format="json",
            HTTP_X_PULSE_RESULT_RESPONSE="ack",
        )
        self.assertEqual(
            approval.data,
            {
                "approved_count": 1,
                "maybe_count": 1,
                "background_count": 1,
                "excluded_count": 1,
            },
        )
        self.assertEqual(self.post_page(commit).data, {"candidate_count": len(rows)})
        reviewed = self.api.get(self.url_named("review_candidates")).data["candidates"]
        self.assertEqual(
            reviewed,
            [
                {**row, "founder_status": status}
                for row, status in zip(
                    rows, ("auto_approved", "approved", "background", "excluded")
                )
            ],
        )
        self.assertEqual(self.post_page(self.plan([])[1]).status_code, 409)
        self.run.refresh_from_db()
        self.assertLess(len(json.dumps(self.run.result)), 550)
        self.assertEqual(
            SourceExtractionReceipt.objects.filter(
                run=self.run, provider=PROVIDER
            ).count(),
            len(pages),
        )

    def test_final_candidate_commit_requires_the_run_and_binding_to_share_a_startup(self):
        from organizations.models import Organization

        _, commit = self.plan([])
        other = Organization.objects.create(name="Other", domain="other-fixture.invalid")
        self.run.organization = other
        self.run.save(update_fields=["organization", "updated_at"])
        previous = self.run.result, self.run.updated_at
        self.assertEqual(self.post_page(commit).status_code, 409)
        self.run.refresh_from_db()
        self.assertEqual((self.run.result, self.run.updated_at), previous)

    def test_retained_backend_owner_rejects_worker_claim_and_final_candidate_commit(self):
        from content_factory.run_ownership import OWNER_RESULT_KEY

        _, commit = self.plan([])
        self.run.result[OWNER_RESULT_KEY] = {"generation": 1}
        self.run.save(update_fields=["result", "updated_at"])
        previous = (self.run.result, self.run.run_request, self.run.status, self.run.current_step, self.run.updated_at)
        self.assertEqual(self.post_page(commit).status_code, 409)
        self.assertEqual(self.api.post(self.url_named("execution"), {"owner": "worker"}, format="json").status_code, 409)
        self.run.refresh_from_db()
        self.assertEqual((self.run.result, self.run.run_request, self.run.status,
                          self.run.current_step, self.run.updated_at), previous)

    def test_empty_plan_and_execution_fence(self):
        self.api.credentials(
            HTTP_X_API_KEY="test-work-units", HTTP_X_PULSE_EXECUTION_TOKEN="0"
        )
        self.assertEqual(self.post_page(self.plan([])[1]).status_code, 409)
        self.api.credentials(
            HTTP_X_API_KEY="test-work-units", HTTP_X_PULSE_EXECUTION_TOKEN="1"
        )
        self.assertEqual(self.post_page(self.plan([])[1]).data, {"candidate_count": 0})
        self.assertEqual(
            self.api.get(self.url_named("review_candidates")).data["candidates"], []
        )
        self.assertEqual(
            self.post_page({"plan": "d" * 64, "page": 0, "data": "%%%"}).status_code,
            400,
        )

    def test_curation_projection_retains_all_model_fields_only(self):
        month = date(2026, 11, 1)
        StartupEvent.objects.create(
            organization=self.org,
            run=self.run,
            month_bucket=month,
            event_type="product",
            canonical_key="alpha",
            title="Launch",
            evidence_message_ids=["private"],
            event_date=month,
            quantitative_facts=[{"a": 1}],
        )
        StartupMetricObservation.objects.create(
            organization=self.org,
            run=self.run,
            period_month=month,
            source_metadata={"private": "x" * 20000},
            metric_name="Visits",
            metric_key="visits",
            value_text="20",
            value_number=Decimal("20"),
            observed_at=datetime(2026, 11, 2, tzinfo=timezone.utc),
        )
        full = build_timeline_payload(
            organization=self.org, run=self.run, requested_months=[month]
        )
        narrow = build_timeline_payload(
            organization=self.org, run=self.run, requested_months=[month], curation=True
        )
        self.assertNotIn("private", json.dumps(narrow))
        self.assertIn("private", json.dumps(full))
        for kind in ("events", "metrics"):
            before = full["months"][str(month)][kind][0]
            after = narrow["months"][str(month)][kind][0]
            expected_exclusions = (
                {
                    "date_precision",
                    "evidence_message_ids",
                    "evidence_attachment_ids",
                    "source_thread_ids",
                    "merge_notes",
                }
                if kind == "events"
                else {
                    "source_metadata",
                    "source_record_ids",
                    "evidence_attachment_ids",
                    "evidence_message_ids",
                }
            )
            self.assertEqual(
                after, {k: v for k, v in before.items() if k not in expected_exclusions}
            )
