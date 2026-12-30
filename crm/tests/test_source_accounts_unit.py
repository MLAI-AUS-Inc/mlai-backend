"""Combining approved calendars never multiplies guests or borrows access."""
from unittest.mock import Mock, patch
from django.test import SimpleTestCase, override_settings
from crm.luma_sync import build_luma_service
from crm.source_accounts import CombinedLumaSource
from integrations.services.luma import LumaAPIError


class CombinedCalendarTests(SimpleTestCase):
    def source(self, rows):
        source = Mock()
        source.list_crm_events.return_value = rows
        source.list_guests.return_value = [{"guest":{"id":"one"}}]
        return source

    def test_view_listing_and_host_account_collapse_to_one_event(self):
        a = self.source([{"id":"event","platform":"luma","access":"view","name":"Sydney"}])
        b = self.source([{"id":"event","platform":"luma","access":"manage","name":"Sydney"}])
        source = CombinedLumaSource({"calendar":a,"host":b})
        rows = source.list_crm_events()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["access"],"manage")
        self.assertEqual(set(rows[0]["crm_sources"]),{"calendar","host"})
        self.assertEqual(len(source.list_guests(event_id="event")),1)
        a.list_guests.assert_not_called()
        b.list_guests.assert_called_once()

    def test_external_and_view_only_events_never_read_guests(self):
        a = self.source([{"id":"external","platform":"external","access":"manage"},
                         {"id":"view","platform":"luma","access":"view"}])
        source = CombinedLumaSource({"calendar":a})
        self.assertEqual(len(source.list_crm_events()),2)
        for event_id in ("external","view"):
            with self.assertRaises(LumaAPIError): source.list_guests(event_id=event_id)
        a.list_guests.assert_not_called()

    def test_source_failure_cannot_claim_a_complete_catalogue(self):
        a = self.source([{"id":"a"}]); b = self.source([])
        b.list_crm_events.side_effect = LumaAPIError("unavailable",status_code=503)
        source = CombinedLumaSource({"a":a,"b":b})
        with self.assertRaises(LumaAPIError): source.list_crm_events()
        a.list_guests.assert_not_called(); b.list_guests.assert_not_called()

    def test_resume_does_not_use_disabled_account_or_unrelated_key(self):
        a = self.source([])
        source = CombinedLumaSource({"a":a})
        with patch("crm.models.CrmEvent.objects") as events:
            events.filter.return_value.values_list.return_value.first.return_value = {
                "crm_sources":{"disabled":{"access":"manage","platform":"luma"}}}
            with self.assertRaises(LumaAPIError): source.list_guests(event_id="event")
        a.list_guests.assert_not_called()

    @override_settings(LUMA_AUSTRALIAN_AI_API_KEY="new", LUMA_API_KEY="old", LUMA_LEGACY_SYNC_ENABLED=False)
    @patch("crm.source_accounts.selected_luma_sources")
    def test_legacy_opt_in_cannot_reactivate_retired_key(self, selected):
        selected.return_value = [Mock(pk=10, access_token="old"), Mock(pk=18, access_token="other")]
        self.assertEqual(list(build_luma_service().sources), ["australian_ai", "connection:18"])

    @override_settings(LUMA_AUSTRALIAN_AI_API_KEY="new", LUMA_API_KEY="old")
    @patch("crm.source_accounts.selected_luma_sources", return_value=[])
    def test_community_sources_retain_authority_after_stored_route_reordering(self, _):
        source = build_luma_service()
        self.assertEqual(list(source.sources), ["australian_ai", "community"])
        self.assertEqual([s.api_key for s in source.sources.values()], ["new", "old"])
        access = {"platform": "luma", "access": "manage"}
        primary = self.source([{**access, "id": "shared", "access": "view"}])
        legacy = self.source([{**access, "id": "shared"}])
        source.sources = {"australian_ai": primary, "community": legacy}
        self.assertTrue(source.preserve_preferences)
        self.assertEqual(source.list_crm_events()[0]["crm_sources"], {
            "australian_ai": {**access, "access": "view"}, "community": access,
        })
        source.list_guests(event_id="shared")
        legacy.list_guests.assert_called_once_with(event_id="shared", approval_status=None)
        primary.list_guests.assert_not_called()
        with patch("crm.models.CrmEvent.objects") as model:
            model.filter.return_value.values_list.return_value.first.return_value = {
                "crm_sources": {"community": access, "australian_ai": access},
            }
            source.list_guests(event_id="both")
        primary.list_guests.assert_called_once_with(event_id="both", approval_status=None)
        self.assertTrue(source.can_read_guests(access))
        with override_settings(LUMA_LEGACY_SYNC_ENABLED=False):
            retired = build_luma_service()
            self.assertEqual(list(retired.sources), ["australian_ai"])
            self.assertFalse(retired.can_read_guests(access))
