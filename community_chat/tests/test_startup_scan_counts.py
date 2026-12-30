"""Database-free startup scan counts contract, privacy and access tests."""
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import startup_scan_counts as counts
from community_chat.startup_portfolio_views import SecurityScansView


@override_settings(
    MY_STARTUP_STAFF_CONSOLE_ENABLED=True,
    CYBERTEST_BILLING_API_KEY="synthetic-counts-key-0123456789012345",
    CYBERTEST_ENTRY_PRODUCTION_ENABLED=True,
    CYBERTEST_APP_ORIGIN="https://chat.mlai.au",
    CYBERTEST_BASE_PATH="/cybertest",
)
class ScanCountsTests(SimpleTestCase):
    def setUp(self):
        self.id = str(uuid4())
        self.company = str(uuid4())
        self.workspace = str(uuid4())
        self.checkout = str(uuid4())
        self.receipt = {"actor": "1234", "workspaceId": self.workspace,
                        "auditId": self.id, "checkoutId": self.checkout}
        self.startup = {"startupId": self.company, "startup": "Example"}
        self.row = dict(id=self.id, scannedAt="2026-12-17T02:00:00.000Z",
                        critical=2, severe=None, high=3, medium=4, low=0,
                        info=0, unrated=1, pending=7, fixed=3)

    def receipts(self, more=False):
        return {self.id: self.receipt}, {self.id: self.startup}, more

    def request(self, *, staff=True, admin=True, query=""):
        request = APIRequestFactory().get("/admin/startups/security/" + query)
        force_authenticate(request, user=SimpleNamespace(is_staff=staff, is_authenticated=True))
        with (patch.object(SecurityScansView, "throttle_classes", ()),
              patch("community_chat.admin_views.is_mlai_admin_request", return_value=admin),
              patch("content_factory.staff_console.require_mlai_admin")):
            return SecurityScansView.as_view()(request)

    def test_section_and_admin_gate_enforced_before_any_scan_access(self):
        with patch.object(counts, "scan_page") as fetch:
            self.assertEqual(self.request(admin=False).status_code, 403)
            self.assertEqual(self.request(staff=False).status_code, 403)
            with self.settings(MY_STARTUP_STAFF_CONSOLE_ENABLED=False):
                self.assertEqual(self.request().status_code, 403)
            self.assertEqual(self.request(query="?offset=-1").status_code, 400)
            fetch.assert_not_called()

    def test_signed_receipt_and_strict_response_projection(self):
        raw = dict(self.row, repository="sensitive", issueKey="sensitive", title="sensitive")
        with (patch.object(counts, "_receipts", return_value=self.receipts(more=True)),
              patch.object(counts.requests, "post") as post):
            upstream = post.return_value.__enter__.return_value
            upstream.status_code = 200
            upstream.iter_content.return_value = [json.dumps({"scans": [raw]}).encode()]
            response = self.request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        expected = {field: self.row[field] for field in counts.COUNT_FIELDS}
        self.assertEqual(response.data, {"next": 40, "scans": [
            {**self.startup, **expected, "scannedAt": "2026-12-17T02:00:00+00:00"}
        ]})
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://chat.mlai.au/cybertest/internal/scan-counts")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(json.loads(kwargs["data"]), [self.receipt])
        timestamp = kwargs["headers"]["X-MLAI-Time"].encode()
        self.assertEqual(kwargs["headers"]["X-MLAI-Signature"], hmac.new(
            b"synthetic-counts-key-0123456789012345",
            b"mlai-scan-counts-v1\n" + timestamp + b"\n" + kwargs["data"], hashlib.sha256,
        ).hexdigest())

    def test_disabled_production_integration_never_sends_receipts(self):
        with (self.settings(CYBERTEST_ENTRY_PRODUCTION_ENABLED=False),
              patch.object(counts, "_receipts", return_value=self.receipts()),
              patch.object(counts.requests, "post") as post):
            self.assertEqual(self.request().status_code, 503)
            post.assert_not_called()

    def test_invalid_and_duplicate_rows_or_outages_do_not_become_zero(self):
        for rows in [[{**self.row, "id": "wrong"}], [self.row, self.row],
                     [{**self.row, "high": True}], [{**self.row, "medium": -1}],
                     [{**self.row, "scannedAt": "not a date"}], [{}], None]:
            with (patch.object(counts, "_receipts", return_value=self.receipts()),
                  patch.object(counts, "_read_counts", return_value=rows)):
                self.assertEqual(self.request().status_code, 503)
        with (patch.object(counts, "_receipts", return_value=self.receipts()),
              patch.object(counts.requests, "post", side_effect=counts.requests.Timeout("private"))):
            response = self.request()
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private", str(response.data))

    def test_only_a_verified_company_and_workspace_pair_may_be_sent(self):
        binding = {"subject": self.company, "workspace": self.workspace, "company__name": "Example"}
        valid = dict(binding, id=self.checkout, audit_id=self.id, actor="1234")
        with (patch.object(counts, "test_organization_ids", return_value={123}),
              patch.object(counts.CybertestCompanyBinding.objects, "filter") as bindings,
              patch.object(counts.CybertestCheckout.objects, "filter") as receipts):
            active = bindings.return_value.exclude.return_value.exclude.return_value
            active.annotate.return_value.exclude.return_value.values.return_value = [binding]
            eligible = receipts.return_value.annotate.return_value.filter.return_value.order_by.return_value
            eligible.values.return_value = [valid, dict(valid, subject=str(uuid4())),
                                            dict(valid, workspace=str(uuid4()))]
            self.assertEqual(counts._receipts(0), self.receipts())
            bindings.assert_called_once_with(is_active=True, verified_at__isnull=False, company__closed_at__isnull=True)
            bindings.return_value.exclude.assert_called_once_with(company__organization_id__in={123})
            receipts.assert_called_once_with(test_mode=False, dispatched_at__isnull=False, audit_id__isnull=False)
            eligible.values.return_value = []
            with patch.object(counts, "_read_counts") as fetch:
                self.assertEqual(counts.scan_page(0), {"scans": [], "next": None})
                fetch.assert_not_called()
