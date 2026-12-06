from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIRequestFactory

from integrations import api_views_reconciliation as views, models
from integrations.services.monthly_reconciliation_budget import MAX_ROWS, MAX_BYTES
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun


class MonthlyReconciliationAdmissionTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Small Co", domain="budget.invalid")
        self.run = ContentFactoryRun.objects.create(organization=self.org, domain=self.org.domain, run_id="budget-run", workflow="startup_monthly_update", run_request={})

    def get_context(self):
        request = APIRequestFactory().get("/", {"run_id":self.run.run_id, "domain":self.org.domain, "pulse_view":"bounded-monthly-v1"})
        with patch.object(views, "_organization_or_response", return_value=(self.org, None)), \
             patch.object(views, "_reconciliation_run_or_response", return_value=(self.run,None)):
            return views.ReconciliationEnrichmentContextView.as_view(authentication_classes=[], permission_classes=[])(request).data

    def payouts(self, count=1):
        model = models.StripePayoutReconciliation
        return model.objects.bulk_create([model(organization=self.org, payout_id=f"p{i}", status=model.STATUS_NEEDS_REVIEW) for i in range(count)])

    def test_empty_and_oversized_organization_avoid_context_construction(self):
        with patch.object(views,"build_reconciliation_enrichment_context",side_effect=AssertionError("unbounded context build")):
            self.assertEqual(self.get_context()["candidates"], [])
            self.payouts(MAX_ROWS + 1)
            self.assertEqual(self.get_context()["monthly_budget"], "deferred")

    def test_large_single_payout_json_avoids_context_construction(self):
        payout = self.payouts()[0]
        payout.report_payload = {"oversized": "x"*(2*MAX_BYTES)}
        payout.save(update_fields=["report_payload"])
        with patch.object(views,"build_reconciliation_enrichment_context",side_effect=AssertionError("unbounded context build")):
            self.assertEqual(self.get_context()["monthly_budget"], "deferred")

    def test_deferred_submission_leaves_unrelated_founder_inputs_unloaded(self):
        self.run.run_request = {"manual_summary": "x" * (2 * MAX_BYTES)}
        self.run.save(update_fields=["run_request"])
        scoped = ContentFactoryRun.objects.defer("run_request", "result").get(pk=self.run.pk)
        self.payouts(MAX_ROWS + 1)
        request = APIRequestFactory().post("/", {
            "run_id": self.run.run_id,
            "domain": self.org.domain,
            "pulse_view": "bounded-monthly-v1",
            "suggestions": [],
        }, format="json")
        with (
            patch.object(views, "_organization_or_response", return_value=(self.org, None)),
            patch.object(views, "_reconciliation_run_or_response", return_value=(scoped, None)),
            patch.object(views, "save_reconciliation_suggestions") as save,
            patch.object(views, "save_statement_suggestions") as save_statements,
        ):
            response = views.ReconciliationEnrichmentContextView.as_view(authentication_classes=[], permission_classes=[])(request)
        self.assertEqual(response.data["monthly_budget"], "deferred")
        self.assertIn("run_request", scoped.get_deferred_fields())
        save.assert_not_called()
        save_statements.assert_not_called()

    def test_small_complete_context_has_the_same_accounting_data(self):
        payout = self.payouts()[0]
        payout.report_payload = {"revenue_groups": [{"source_type": "luma_event", "source_id":"luma-small", "name":"Small"}]}
        payout.save(update_fields=["report_payload"])
        context = self.get_context()
        self.assertEqual(context["monthly_budget"], "complete")
        self.assertEqual([(x["payout_id"], x["source_id"]) for x in context["candidates"]], [("p0","luma-small")])
        self.assertEqual(context["statement_candidates"], [])
