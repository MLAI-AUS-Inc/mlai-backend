from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from roo.boost_alerts import _find_sent, alert_destination
from roo.boost_verification import ROOM, SLACK_ROOM, WORKSPACE, mirror_create_decision


@override_settings(
    COMMUNITY_CHAT_BOOST_VERIFY_FROM=200,
    COMMUNITY_CHAT_BOOST_VERIFICATION_ENABLED=True,
    BOOST_MODERATION_ALERT_SLACK_CHANNEL_ID="CPRIVATE123",
)
class BoostRecoveryUnitTests(SimpleTestCase):
    def test_new_native_mirror_waits_for_decision_and_rejection_cancels(self):
        delivery = {
            "source_platform": "buzz", "target_platform": "slack", "delivery_type": "create",
            "source_channel_id": ROOM, "target_channel_id": SLACK_ROOM,
            "source_message_id": "a" * 64, "created_at": 300,
        }
        with patch("roo.boost_verification.native_work") as work, patch(
            "roo.boost_verification.native_boost_route", return_value=None,
        ) as route:
            state = work.return_value.values_list.return_value.first
            state.return_value = None
            self.assertEqual(mirror_create_decision(delivery), "wait")
            route.return_value = "paid"
            self.assertEqual(mirror_create_decision(delivery), "allow")
            state.return_value = "removal_pending"
            self.assertEqual(mirror_create_decision(delivery), "cancel")
            self.assertEqual(mirror_create_decision({**delivery, "created_at": 199}), "allow")
            self.assertEqual(mirror_create_decision({**delivery, "source_parent_message_id": "parent"}), "allow")

    def test_alert_destination_requires_the_private_team_bound_channel(self):
        client = Mock()
        client.auth_test.return_value = {"team_id": WORKSPACE, "user_id": "UBOT"}
        info = {"id": "CPRIVATE123", "is_private": True, "is_member": True}
        client.conversations_info.return_value = {"channel": info}
        self.assertEqual(alert_destination(client), ("CPRIVATE123", "UBOT"))
        for invalid in ({"is_private": False}, {"is_ext_shared": True}, {"is_member": False}):
            client.conversations_info.return_value = {"channel": {**info, **invalid}}
            with self.assertRaises(ValueError):
                alert_destination(client)

    def test_uncertain_send_uses_only_the_designated_bots_message(self):
        client = Mock()
        client.conversations_history.side_effect = [
            {"messages": [{"user": "UMEMBER", "text": "Incident a", "ts": "10.0"}],
             "response_metadata": {"next_cursor": "next"}},
            {"messages": [{"user": "UBOT", "text": "Incident a", "ts": "11.0"}]},
        ]
        self.assertEqual(_find_sent(client, "CPRIVATE123", "UBOT", "Incident a", "0"), "11.0")
