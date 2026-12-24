"""Database-free coverage for a community account alongside separate founder accounts."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from integrations.services import external_connectors as connectors
from integrations.services import luma_sync
from integrations.services.luma import COMMUNITY_CALENDARS, LumaAttendeeReportService
from integrations.services.luma_accounts import luma_connection_key
from integrations.services.reconciliation import (
    ReconciliationReportService,
    luma_service_for_organization,
)
from org_memory.connectors import structured_aggregates as memory
from startup_updates.event_sources import fetch_event_page
from startup_updates.preflight import probe_source


@override_settings(
    LUMA_COMMUNITY_ORGANIZATION_ID=42,
    LUMA_COMMUNITY_CONNECTION_ID=81,
    LUMA_AUSTRALIAN_AI_API_KEY="primary",
    LUMA_API_KEY="legacy",
    LUMA_LEGACY_SYNC_ENABLED=True,
)
class LumaConnectionRoutingTests(SimpleTestCase):
    def setUp(self):
        self.org = SimpleNamespace(pk=42)
        self.account = SimpleNamespace(
            pk=81, id=81, provider="luma", organization_id=42, organization=self.org,
            external_account_id="historical-id", access_token="legacy", status="connected",
            provider_metadata={}, user=SimpleNamespace(pk=91), sync_cursor={}, save=Mock(),
        )
        self.requests = []
        mock = patch.object(LumaAttendeeReportService, "_get", autospec=True, side_effect=self.get)
        mock.start()
        self.addCleanup(mock.stop)

    def get(self, service, path, *, params):
        key = service.api_key
        self.requests.append((key, path, params.get("event_id")))
        if path == "/v1/calendars/events/list":
            def event(name, manager, year="2021"):
                return {
                    "id": name, "name": name, "platform": "luma",
                    "access": "manage" if key == manager else "view",
                    "start_at": f"{year}-01-01T01:00:00Z",
                    "end_at": f"{year}-01-01T04:00:00Z",
                }

            return {"entries": [
                event("New", "primary"), event("Shared", "legacy"),
                event("Partner", None), event("Future", "primary", "2099"),
            ], "has_more": False}
        if path == "/v1/events/guests/get":
            return {"event_ticket_orders": [
                {"id": "order", "is_captured": True, "currency": "aud", "amount": 500}
            ]}
        if path == "/v1/event/get-guests":
            return {"entries": [{"guest": {"id": "guest"}}], "has_more": False}
        self.fail("Unexpected provider route")

    def test_requires_matching_connection_organisation_status_and_key(self):
        for token in ("primary", "legacy"):
            self.account.access_token = token
            self.assertIs(luma_connection_key(self.account), COMMUNITY_CALENDARS)
        for changes, expected in [
            ({"organization_id": 43}, "legacy"), ({"pk": 82}, "legacy"),
            ({"pk": 82, "access_token": "founder"}, "founder"),
            ({"access_token": "unrelated"}, ""), ({"access_token": " "}, ""),
            ({"status": "disconnected"}, ""), ({"provider": "stripe"}, ""),
        ]:
            with self.subTest(changes=changes):
                row = SimpleNamespace(**{**vars(self.account), **changes})
                self.assertEqual(luma_connection_key(row), expected)
        with override_settings(LUMA_COMMUNITY_ORGANIZATION_ID=0):
            self.assertEqual(luma_connection_key(self.account), "legacy")
        with override_settings(LUMA_COMMUNITY_CONNECTION_ID=0):
            self.assertEqual(luma_connection_key(self.account), "legacy")

    @override_settings(LUMA_LEGACY_SYNC_ENABLED=False)
    def test_legacy_identifier_does_not_send_a_retired_key(self):
        service = LumaAttendeeReportService(api_key=luma_connection_key(self.account))
        self.assertCountEqual([e["id"] for e in service.list_all_events()], ["New", "Future"])
        self.assertEqual(self.requests, [("primary", "/v1/calendars/events/list", None)])
        with override_settings(LUMA_API_KEY=""):
            self.assertEqual(luma_connection_key(self.account), "")
            self.account.access_token = "primary"
            self.assertIs(luma_connection_key(self.account), COMMUNITY_CALENDARS)

    @patch("integrations.models.ExternalServiceConnection.objects")
    def test_payout_uses_pinned_connection_and_routes_only_unique_managed_matches(self, objects):
        candidates = objects.filter.return_value.exclude.return_value
        candidates.filter.return_value.first.return_value = self.account
        report = ReconciliationReportService(luma_service=luma_service_for_organization(self.org))
        candidates.filter.assert_called_once_with(pk=self.account.pk)
        candidates.order_by.assert_not_called()
        for name, manager in [("Shared", "legacy"), ("New", "primary"), ("Partner", None)]:
            result = report._luma_order_attribution(
                txn={"amount": 500, "currency": "aud"}, source={}, intent={},
                metadata={"email": "person@example.invalid"}, description=name,
            )
            if manager is None:
                self.assertIsNone(result)
            else:
                self.assertEqual(result["event_api_id"], name)
                self.assertEqual(self.requests[-1], (manager, "/v1/events/guests/get", name))
        self.assertEqual(len(self.requests), 4)

    @patch("integrations.models.ExternalServiceConnection.objects")
    def test_unavailable_pin_or_missing_org_never_falls_back_to_another_calendar(self, objects):
        candidates = objects.filter.return_value.exclude.return_value
        candidates.filter.return_value.first.return_value = None
        self.assertIsNone(luma_service_for_organization(self.org))
        self.assertIsNone(luma_service_for_organization(None))
        self.assertIsNone(ReconciliationReportService(luma_service=None).luma_service)
        candidates.order_by.assert_not_called()
        self.account.organization_id = 43
        self.account.access_token = "founder"
        candidates.order_by.return_value.first.return_value = self.account
        service = luma_service_for_organization(SimpleNamespace(pk=43))
        self.assertEqual(service.api_key, "founder")
        self.assertFalse(service._sources)
        self.assertEqual(self.requests, [])

    @patch("integrations.models.ExternalServiceConnection.objects")
    @patch("integrations.services.source_accounts.report_connection")
    def test_pulse_probes_both_and_fetches_managed_events_under_the_run_pin(self, choose, objects):
        choose.return_value = self.account
        result = probe_source("luma", user=self.account.user, organization=self.org)
        self.assertEqual(result["connectionId"], self.account.pk)
        self.assertEqual([key for key, _, _ in self.requests], ["primary", "legacy"])
        objects.filter.return_value.exclude.return_value.first.return_value = self.account
        run = SimpleNamespace(run_request={"source_connection_pins": {"luma": self.account.pk}})
        rows, state = fetch_event_page(run, self.account, "luma", {})
        objects.filter.assert_called_with(
            pk=self.account.pk, user=self.account.user, organization_id=42, provider="luma"
        )
        self.assertEqual({row["event_id"] for row in rows}, {"New", "Shared"})
        self.assertTrue(state["complete"])
        self.assertEqual(len(self.requests), 4)

    @patch.object(connectors, "_latest_luma_connection")
    def test_picker_rejects_old_provider_cursor_before_importing(self, latest):
        latest.return_value = self.account
        with self.assertRaisesRegex(connectors.ConnectorConfigurationError, "first page"):
            connectors.serialize_luma_events(self.account.user, cursor="vendor-cursor")
        self.assertEqual(self.requests, [])

    def test_sync_reuses_routes_and_preserves_future_events_for_reconciliation(self):
        with (
            patch.object(luma_sync.transaction, "atomic"),
            patch.object(luma_sync.LumaEventSelection, "objects"),
            patch.object(luma_sync.StartupMetricObservation, "objects"),
            patch("integrations.services.source_accounts.metric_account_filter"),
            patch.object(luma_sync, "publish_luma_event_metrics", return_value=[]) as metrics,
            patch.object(luma_sync, "upsert_luma_event_catalog", return_value=3) as catalogue,
        ):
            luma_sync.sync_luma_connection(self.account)
        self.assertEqual(metrics.call_args.kwargs["connection_id"], self.account.pk)
        ids = [row["event"]["id"] for row in catalogue.call_args.kwargs["events"]]
        self.assertCountEqual(ids, ["New", "Shared", "Future"])
        self.assertCountEqual(
            [(key, event_id) for key, _, event_id in self.requests if event_id],
            [("primary", "New"), ("legacy", "Shared")],
        )
        self.assertEqual(len(self.requests), 4)

    @patch.object(memory, "_upsert_artifact")
    @patch.object(memory.LumaEventSelection, "objects")
    def test_memory_guests_remain_limited_to_approved_managed_events(self, objects, upsert):
        config = SimpleNamespace(connection=self.account, organization_id=42)
        scopes = {"events": {"Shared": Mock(), "Partner": Mock()}, "aggregates": {}}
        objects.filter.return_value = []
        memory._luma_artifacts(config, scopes, "scan")
        objects.filter.assert_called_once_with(connection=self.account, event_id__in={"Shared"})
        self.assertEqual(self.requests[-1], ("legacy", "/v1/event/get-guests", "Shared"))
        self.assertEqual(len(self.requests), 3)
        upsert.assert_called_once()
        self.assertFalse(upsert.call_args.kwargs["dimensions"]["attendee_pii_included"])
        config.organization_id = 43
        with self.assertRaises(memory.StructuredAggregateProviderError):
            memory._luma_artifacts(config, scopes, "scan")
        self.assertEqual(len(self.requests), 3)
