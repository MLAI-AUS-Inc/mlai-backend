"""Exercise durable work-unit storage through the real worker endpoints."""

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from integrations.models import ExternalServiceConnection, GoogleConnection
from organizations.models import Organization
from startup_updates.data_deletion import _scrub_runs
from startup_updates.models import SourceExtractionReceipt, StartupProfile, UserStartupBinding
from startup_updates.work_units import MAX_WORK_UNIT_BYTES
from workflow_runs.models import ContentFactoryRun


@override_settings(MLAI_API_KEY="test-work-units")
class PulseWorkUnitTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Fixture", domain="work-units.invalid")
        user = get_user_model().objects.create_user(email="fixture@work-units.invalid")
        self.binding = UserStartupBinding.objects.create(user=user, organization=self.org)
        StartupProfile.objects.create(organization=self.org)
        self.run = self.create_run("work-units-one")
        self.key = "d" * 64
        self.url = self.url_for(self.run)
        self.api = APIClient()
        self.api.credentials(HTTP_X_API_KEY="test-work-units", HTTP_X_PULSE_EXECUTION_TOKEN="1")

    def create_run(self, run_id):
        return ContentFactoryRun.objects.create(
            organization=self.org, domain=self.org.domain, workflow="startup_monthly_update",
            run_id=run_id, status="running",
            run_request={"organization_id": self.org.pk, "binding_id": self.binding.pk, "input_sources": []},
            result={"_pulse_execution": {"token": 1}},
        )

    def url_for(self, run):
        return reverse("startup_updates_work_unit", args=[run.run_id, self.key])

    def test_first_writer_wins_across_reclaims_and_runs_are_isolated(self):
        self.assertEqual(self.api.get(self.url).status_code, 404)
        value = {"notes": ["first", "日本語"]}
        first = self.api.put(self.url, {"value": value}, format="json")
        self.assertEqual((first.status_code, first.data), (200, {"value": value}))
        claim = self.api.post(reverse("startup_updates_execution", args=[self.run.run_id]),
                              {"owner": "second-worker"}, format="json")
        self.assertEqual(claim.status_code, 200, claim.data)
        self.assertEqual(claim.data["work_units_protocol"], 1)
        self.assertEqual(claim.data["max_work_unit_bytes"], MAX_WORK_UNIT_BYTES)
        self.assertEqual(self.api.get(self.url).status_code, 409)
        self.assertEqual(self.api.put(self.url, {"value": "stale"}, format="json").status_code, 409)
        self.api.credentials(HTTP_X_API_KEY="test-work-units", HTTP_X_PULSE_EXECUTION_TOKEN=str(claim.data["token"]))
        replay = self.api.put(self.url, {"value": "second"}, format="json")
        self.assertEqual((replay.status_code, replay.data), (200, {"value": value}))
        self.assertEqual(self.api.get(self.url).data, {"value": value})
        other = self.create_run("work-units-two")
        self.api.credentials(HTTP_X_API_KEY="test-work-units", HTTP_X_PULSE_EXECUTION_TOKEN="1")
        other_url = self.url_for(other)
        self.assertEqual(self.api.get(other_url).status_code, 404)
        self.assertEqual(self.api.put(other_url, {"value": None}, format="json").data, {"value": None})
        self.assertEqual(SourceExtractionReceipt.objects.count(), 2)

    def test_limits_apply_to_actual_wire_body_and_reject_bad_keys_or_shape(self):
        pad = MAX_WORK_UNIT_BYTES - len(b'{"value":""}')
        body = b'{"value":"' + b'x' * pad + b'"}'
        self.assertEqual(self.api.put(self.url, body, content_type="application/json").status_code, 200)
        self.assertEqual(self.api.put(self.url, body + b" ", content_type="application/json").status_code, 400)
        self.assertEqual(self.api.put(self.url, {"other": None}, format="json").status_code, 400)
        self.assertEqual(self.api.put(self.url, "value", content_type="text/plain").status_code, 415)
        self.assertEqual(self.api.get(self.url.replace(self.key, self.key.upper())).status_code, 404)

    def test_erasure_or_changed_source_authority_denies_access(self):
        self.api.put(self.url, {"value": {"summary": "source-derived"}}, format="json")
        self.assertTrue(SourceExtractionReceipt.objects.filter(run=self.run).exists())
        original = self.run.run_request
        for changes in [
            {"source_preflight_version": 1, "source_preflight_complete": False},
            {"source_connection_pins": {"linear": 1000000}},
            {"input_sources": ["slack"]},
        ]:
            with self.subTest(changes=changes):
                ContentFactoryRun.objects.filter(pk=self.run.pk).update(run_request={**original, **changes})
                self.assertEqual(self.api.get(self.url).status_code, 409)
                self.assertEqual(self.api.put(self.url, {"value": "later"}, format="json").status_code, 409)
        _scrub_runs([self.run], request_id="erase-test", reason="test")
        self.assertFalse(SourceExtractionReceipt.objects.filter(run=self.run).exists())
        self.assertEqual(self.api.get(self.url).status_code, 409)
        self.assertEqual(self.api.put(self.url, {"value": "later"}, format="json").status_code, 409)

    def test_legacy_gmail_pin_preserves_unprojected_request_and_result(self):
        google = GoogleConnection.objects.create(user=self.binding.user, organization=self.org,
                                                  google_email=self.binding.user.email, scope="gmail.readonly")
        self.binding.google_connection = google
        self.binding.save(update_fields=["google_connection"])
        self.run.run_request.update(input_sources=["gmail"], unrelated={"evidence": "retained"})
        self.run.result["legacy_records"] = ["still retained"]
        self.run.save(update_fields=["run_request", "result"])
        response = self.api.put(self.url, {"value": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.run.refresh_from_db()
        self.assertEqual(self.run.run_request["google_connection_id"], google.pk)
        self.assertEqual(self.run.run_request["unrelated"], {"evidence": "retained"})
        self.assertEqual(self.run.result["legacy_records"], ["still retained"])

    def test_slack_pin_preserves_scope_and_rejects_a_replaced_authority(self):
        slack = ExternalServiceConnection.objects.create(user=self.binding.user, organization=self.org,
                                                         provider="slack", access_token="fixture-slack-token")
        self.run.run_request.update(input_sources=["slack"], unrelated={"source": "retained"})
        self.run.save(update_fields=["run_request"])
        response = self.api.put(self.url, {"value": 1}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.run.refresh_from_db()
        self.assertEqual(self.run.run_request["external_context"]["slack"]["authority"]["connection_id"], slack.pk)
        self.assertEqual(self.run.run_request["unrelated"], {"source": "retained"})
        self.assertEqual(self.api.get(self.url).status_code, 200)
        slack.provider_metadata = {"mlai_slack_oauth_generation": 1}
        slack.save(update_fields=["provider_metadata"])
        self.assertEqual(self.api.get(self.url).status_code, 409)

    def test_reads_project_authority_and_require_worker_key_and_token(self):
        self.api.put(self.url, {"value": True}, format="json")
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.api.get(self.url).status_code, 200)
        run_reads = [q["sql"] for q in captured if 'FROM "content_factory_run"' in q["sql"]]
        self.assertTrue(run_reads)
        for sql in run_reads:
            projection = sql.split(" FROM ")[0]
            self.assertNotIn(', "content_factory_run"."result",', projection)
            self.assertNotIn(', "content_factory_run"."run_request",', projection)
        self.api.credentials(HTTP_X_API_KEY="test-work-units")
        self.assertEqual(self.api.get(self.url).status_code, 409)
        self.api.credentials()
        self.assertEqual(self.api.get(self.url).status_code, 403)
