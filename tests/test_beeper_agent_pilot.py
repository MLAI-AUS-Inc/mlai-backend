import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts.check_beeper_agent_pilot import AuthorisationRequired, ProbeError, chat_totals, check, inventory


class BeeperPilotTests(unittest.TestCase):
    def test_scoped_pagination_suppresses_names_and_previews(self):
        bridge = {"id": "test/id", "type": "test", "provider": "cloud"}
        account = {"bridge": bridge, "accountID": "scoped", "status": "connected"}
        room = {"accountID": "scoped", "id": "1", "type": "single", "title": "personal",
                "preview": {"text": "private text"}}
        group = {**room, "id": "2", "type": "group", "isReadOnly": True}
        merged = {**room, "id": "3", "merge": {"chatIDs": ["1", "4"]}}
        def read(path):
            if path == "/v1/bridges":
                return {"items": [{"displayName": "Unrelated"},
                                  {**bridge, "displayName": "Muse", "accounts": [account]}]}
            if path == "/v1/bridges/test%2Fid/login-flows":
                return {"items": [{"id": "flow"}]}
            parsed = urlsplit(path)
            self.assertEqual(parsed.path, "/v1/chats")
            query = parse_qs(parsed.query)
            self.assertEqual(query["accountIDs"], ["scoped"])
            if "cursor" not in query:
                return {"items": [room], "hasMore": True, "oldestCursor": "a&b"}
            self.assertEqual(query["cursor"], ["a&b"])
            return {"items": [room, group, merged], "hasMore": False}
        result = inventory(read, "meta-muse")
        self.assertEqual(result, {"state": "inventory_available", "login_flows": 1,
                                  "connected": [{"direct": 1, "group": 1, "merged": 1, "read_only": 1}]})
        self.assertNotIn("private text", json.dumps(result))

    def test_absent_or_unconnected_bridge(self):
        self.assertEqual(inventory(lambda _: {"items": []}, "grok-bot"), {"state": "bridge_unavailable"})
        bridge = {"displayName": "Grok Bots", "id": "a", "type": "b", "accounts": []}
        def read(path):
            return {"items": [bridge] if path == "/v1/bridges" else []}
        self.assertEqual(inventory(read, "grok-bot")["state"], "no_connected_account")

    def test_cross_account_result_is_refused(self):
        with self.assertRaises(ProbeError):
            chat_totals(lambda _: {"items": [{"id": "r", "accountID": "other", "type": "single"}],
                                   "hasMore": False}, "scoped")

    def test_unknown_or_repeated_cursor_is_refused(self):
        for page in ({"items": []}, {"items": [], "hasMore": True, "oldestCursor": "same"}):
            with self.subTest(page=page), self.assertRaises(ProbeError):
                chat_totals(lambda _: page, "scoped")

    def test_ambiguous_bridge_or_foreign_account_is_refused(self):
        bridge = {"id": "a", "type": "test", "provider": "cloud"}
        for owner in ({**bridge, "id": "other"}, {**bridge, "type": "other"}):
            account = {"status": "connected", "accountID": "a", "bridge": owner}
            def read(path):
                return {"items": [{**bridge, "displayName": "Muse", "accounts": [account]}]
                        if path == "/v1/bridges" else []}
            with self.assertRaises(ProbeError):
                inventory(read, "meta-muse")
        with self.assertRaises(ProbeError):
            inventory(lambda _: {"items": [{"displayName": "Muse"}] * 2}, "meta-muse")

    @patch("scripts.check_beeper_agent_pilot.read_local")
    def test_incomplete_setup_never_reads_protected_inventory(self, read):
        for state in ("needs-login", "initializing", "needs-verification", "unexpected"):
            read.reset_mock()
            read.return_value = {"state": state}
            self.assertNotEqual(check(26473, "meta-muse", "qa")["state"], "inventory_available")
            read.assert_called_once_with(26473, "/v1/app/setup", "qa")
        read.side_effect = AuthorisationRequired()
        self.assertEqual(check(26473, "meta-muse", None)["state"], "qa_api_authorisation_required")
