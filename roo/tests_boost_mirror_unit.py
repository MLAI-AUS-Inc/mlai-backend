from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from integrations.services.community_bridge.buzz import BuzzBridgeError
from roo.boost_mirror import mirror_removal_status


class BoostMirrorStatusTests(SimpleTestCase):
    admission = SimpleNamespace(
        workspace_id="TTEST", channel_id="CBOOST", root_message_ts="1800000000.000001",
        poster_slack_id="UABCD",
    )

    def setUp(self):
        super().setUp()
        self.mapping = SimpleNamespace(destination_channel_id="922c3b22-8002-4c3c-a37b-ce406a5e606e")
        self.addCleanup(patch.stopall)
        self.channels = patch("roo.boost_mirror.CommunityBridgeChannel.objects").start()
        self.channels.filter.return_value.first.return_value = self.mapping
        self.deliveries = patch("roo.boost_mirror.CommunityBridgeDelivery.objects").start().filter.return_value
        self.deliveries.filter.side_effect = self.delivery_query
        self.delete_fenced = True
        self.create_in_flight = False
        self.links = patch("roo.boost_mirror.CommunityBridgeMessageLink.objects").start().filter.return_value
        self.links.exclude.return_value.exists.return_value = False
        self.links.values_list.return_value = ["a" * 64]
        self.links.filter.return_value.exists.return_value = False
        self.lookup = patch("roo.boost_mirror.BuzzBridgeClient.lookup_messages", return_value=[]).start()

    def delivery_query(self, *, delivery_type, **kwargs):
        answer = self.delete_fenced if delivery_type == "delete" else self.create_in_flight
        return SimpleNamespace(exists=lambda: answer)

    def test_acknowledgement_requires_exact_authoritative_readback(self):
        self.lookup.return_value = [{"destination_message_id": "a" * 64}]
        self.assertEqual(mirror_removal_status(self.admission, {"status": "enqueued"}), "pending")
        self.lookup.return_value = []
        self.assertEqual(mirror_removal_status(self.admission, {"status": "duplicate"}), "confirmed")
        self.lookup.assert_called_with(
            channel_id=self.mapping.destination_channel_id,
            source_workspace_id=self.admission.workspace_id, source_channel_id=self.admission.channel_id,
            source_message_ids=[self.admission.root_message_ts], destination_message_ids=["a" * 64],
        )

    def test_missing_route_and_provider_errors_are_unverified(self):
        self.assertEqual(mirror_removal_status(self.admission, {"status": "no_active_mirror"}), "unverified")
        self.lookup.assert_not_called()
        self.lookup.side_effect = BuzzBridgeError("adapter unavailable")
        self.assertEqual(mirror_removal_status(self.admission, {"status": "duplicate"}), "unverified")

    def test_an_existing_link_and_in_flight_create_keep_cleanup_open(self):
        self.create_in_flight = True
        self.assertEqual(mirror_removal_status(self.admission, {"status": "duplicate"}), "pending")
        self.lookup.assert_not_called()
        self.create_in_flight = False
        self.links.filter.return_value.exists.return_value = True
        self.assertEqual(mirror_removal_status(self.admission, {"status": "duplicate"}), "pending")
