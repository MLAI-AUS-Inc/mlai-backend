import base64
import json
from datetime import date
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from organizations.models import Organization
from startup_updates.models import (
    SourceExtractionReceipt,
    StartupEvent,
    StartupMetricObservation,
    StartupProfile,
    UserStartupBinding,
)
from startup_updates.timeline_pages import PAGE_BYTES, PROVIDER
from workflow_runs.models import ContentFactoryRun


@skipUnless(
    connection.vendor == "postgresql",
    "Frozen timeline capture uses one PostgreSQL MVCC statement.",
)
@override_settings(MLAI_API_KEY="timeline-fixture")
class TimelinePageTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Frozen", domain="timeline.invalid")
        user = get_user_model().objects.create_user(email="test@timeline.invalid")
        binding = UserStartupBinding.objects.create(user=user, organization=self.org)
        StartupProfile.objects.create(organization=self.org)
        self.month = "2026-11-01"
        self.run = ContentFactoryRun.objects.create(
            run_id="monthly-timeline",
            workflow="startup_monthly_update",
            status="running",
            domain=self.org.domain,
            organization=self.org,
            result={"_pulse_execution": {"token": 1}},
            run_request={
                "organization_id": self.org.pk,
                "binding_id": binding.pk,
                "input_sources": [],
                "target_month": self.month,
                "current_month": self.month,
                "draft_months": [self.month],
                "source_period_contract": "calendar_month_v1",
                "narrative_period": {
                    "start": "2026-11-01T00:00:00+00:00",
                    "end": "2026-12-01T00:00:00+00:00",
                    "timezone": "UTC",
                },
            },
        )
        self.url = reverse("startup_updates_timeline_pages", args=[self.run.run_id])
        self.api = APIClient()
        self.api.credentials(
            HTTP_X_API_KEY="timeline-fixture", HTTP_X_PULSE_EXECUTION_TOKEN="1"
        )

    def event(self, **fields):
        return StartupEvent.objects.create(
            **(
                {
                    "organization": self.org,
                    "run": self.run,
                    "title": "Launch",
                    "event_type": "update",
                    "canonical_key": "unique",
                    "month_bucket": date(2026, 11, 1),
                    "event_date": date(2026, 11, 10),
                }
                | fields
            )
        )

    def test_frozen_pages_survive_changes_erasure_and_enforce_scope(self):
        large = "Original 日本語. " * 4000
        event = self.event(summary=large, investor_importance=5)
        second = self.event(investor_importance=2, canonical_key="second")
        self.event(run=None, canonical_key="out-of-run")
        self.event(event_date=date(2026, 12, 1), canonical_key="out-of-period")
        metric = StartupMetricObservation.objects.create(
            organization=self.org,
            period_month=self.month,
            metric_key="users",
            metric_name="Users",
            value_text="2",
            value_number=2,
            source_metadata={"private": "report"},
        )
        manifest = self.api.post(self.url)
        self.assertEqual(manifest.status_code, 200, manifest.data)
        self.assertEqual(
            manifest.data["months"][self.month],
            {
                "events": {"count": 2, "high_water": second.pk},
                "metrics": {"count": 1, "high_water": metric.pk},
            },
        )
        StartupEvent.objects.filter(pk=event.pk).update(summary="changed after capture")
        second.delete()
        self.event(canonical_key="later row")
        self.assertEqual(self.api.post(self.url).data, manifest.data)
        data, position = [], [0, 0]
        while position is not None:
            resp = self.api.get(
                self.url,
                {
                    "month": self.month,
                    "kind": "events",
                    "ordinal": position[0],
                    "offset": position[1],
                },
            )
            self.assertEqual(resp.status_code, 200, resp.data)
            self.assertLessEqual(
                sum(len(base64.b64decode(i["data"])) for i in resp.data["parts"]),
                PAGE_BYTES,
            )
            for part in resp.data["parts"]:
                if part["offset"] == 0:
                    data.append(bytearray())
                data[-1].extend(base64.b64decode(part["data"]))
            position = resp.data["next"]
        record, retained = map(json.loads, data)
        self.assertEqual(
            (record["summary"], retained["canonical_key"]), (large, "second")
        )
        result = self.api.get(self.url, {"month": self.month, "kind": "metrics"}).data[
            "parts"
        ][0]
        row = json.loads(base64.b64decode(result["data"]))
        self.assertNotIn("source_metadata", row)
        self.assertEqual(row["value_number"], "2.0000")
        self.api.credentials(
            HTTP_X_API_KEY="timeline-fixture", HTTP_X_PULSE_EXECUTION_TOKEN="2"
        )
        self.assertEqual(
            self.api.get(self.url, {"month": self.month, "kind": "events"}).status_code,
            409,
        )
        self.api.credentials(
            HTTP_X_API_KEY="timeline-fixture", HTTP_X_PULSE_EXECUTION_TOKEN="1"
        )
        SourceExtractionReceipt.objects.filter(
            provider=PROVIDER, source_id__endswith=":metrics"
        ).delete()
        self.assertEqual(
            self.api.get(
                self.url, {"month": self.month, "kind": "metrics"}
            ).status_code,
            409,
        )
