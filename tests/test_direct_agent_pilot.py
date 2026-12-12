import io
import json
import unittest
from unittest.mock import Mock, call, patch

from scripts.check_direct_agent_pilot import CheckFailed, Prerequisite, api_host, check, client, main, tool_challenge


COMMUNITY = "dc7d44bf-7a30-4708-a47c-28f08188be51"
INSTALL = "5fa42eae-d2f9-4949-9b7b-e5a315ce77e1"
DM = "d754ec20-6965-4132-abbb-3abc9b21d9e1"
PATH = f"installations/{INSTALL}/conversation/{DM}/"
LIST = f"installations/?community={COMMUNITY}"
RICH_PATH = PATH + "?presentation=2"
REVISION = "c" * 64


class DirectPilotTests(unittest.TestCase):
    def setUp(self):
        self.row = {"installation_id": INSTALL, "community_id": COMMUNITY, "app_id": "meta-muse",
                    "native_dm_channel_id": DM, "status": "ready"}
        self.owner = Mock()
        self.guest = Mock(side_effect=[self.inventory(), None])

    def inventory(self, *rows):
        return {"community_id": COMMUNITY, "installations": list(rows)}

    def run_check(self, **kwargs):
        return check("meta-muse", COMMUNITY, INSTALL, self.owner, self.guest, **kwargs)

    def test_default_reads_exact_owner_room_and_denies_authenticated_guest(self):
        for provider in ("meta-muse", "grok-bot", "openai-dot"):
            with self.subTest(provider=provider):
                owner = Mock(side_effect=[self.inventory({**self.row, "app_id": provider}),
                                          {"messages": [], "binding_revision": REVISION}])
                guest = Mock(side_effect=[self.inventory(), None])
                self.assertEqual(check(provider, COMMUNITY, INSTALL, owner, guest), "owner_dm_readable_and_hidden_from_guest")
                path = PATH if provider == "openai-dot" else RICH_PATH
                self.assertEqual(owner.call_args_list, [call("GET", LIST), call("GET", path)])
                self.assertEqual(guest.call_args_list, [call("GET", LIST), call("GET", path, expected=404)])

    def test_no_known_binding_is_reported_without_accessing_the_guest_or_any_room(self):
        for install, rows in ((None, []), (None, [self.row]), (INSTALL, []),
                              (INSTALL, [{**self.row, "native_dm_channel_id": None}]),
                              (INSTALL, [{**self.row, "status": "paused"}])):
            with self.subTest(install=install, rows=rows):
                owner = Mock(return_value=self.inventory(*rows))
                with self.assertRaises(Prerequisite):
                    check("meta-muse", COMMUNITY, install, owner, self.guest)
                owner.assert_called_once_with("GET", LIST)
        self.guest.assert_not_called()

    def test_refuses_wrong_provider_or_community_and_ambiguous_ownership(self):
        for rows in [[{**self.row, "app_id": "grok-bot"}], [{**self.row, "community_id": "wrong"}],
                     [self.row, self.row], [{**self.row, "native_dm_channel_id": "../different-room"}]]:
            with self.subTest(rows=rows), self.assertRaises(CheckFailed):
                self.owner.return_value = self.inventory(*rows)
                self.run_check(send_probe=True)
        self.guest.assert_not_called()
        self.owner.side_effect = [self.inventory(self.row), {"messages": [], "binding_revision": REVISION}]
        self.guest.side_effect = [self.inventory(self.row)]
        with self.assertRaisesRegex(CheckFailed, "guest inventory"):
            self.run_check(send_probe=True)
        self.assertTrue(all(call.args[0] == "GET" for call in self.owner.call_args_list))

    @patch("scripts.check_direct_agent_pilot.secrets.token_hex", side_effect=["txn" * 8, "unique"])
    def test_retry_uses_the_same_transaction_and_reply_proves_new_agent_authorship(self, _):
        prompt = "Reply with exactly MLAI-PILOT-unique. Please use no tools."
        sent = {"id": "$owner", "sender": "owner", "text": prompt}
        reply = {"id": "$reply", "sender": "dot", "text": "MLAI-PILOT-unique", "kind": "text"}
        self.owner.side_effect = [self.inventory(self.row), {"binding_revision": REVISION, "messages": [{"id": "$old", "text": "private"}]},
                                  {"event_id": "$owner"}, {"event_id": "$owner"}, {"binding_revision": REVISION, "messages": [sent, reply]}]
        result = self.run_check(send_probe=True)
        self.assertEqual(result, "native_echo_observed_and_dm_hidden_from_guest")
        self.assertNotIn("private", result)
        sends = [call for call in self.owner.call_args_list if call.args[0] == "POST"]
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[0], sends[1])
        self.assertEqual(sends[0].args, ("POST", PATH))
        self.assertEqual(sends[0].kwargs["payload"]["binding_revision"], REVISION)

    def test_grok_routine_accepts_only_a_separate_reply_to_the_current_send(self):
        for parent, expected in (("$owner", True), (None, False), ("$someone-else", False)):
            with self.subTest(parent=parent), patch("scripts.check_direct_agent_pilot.secrets.token_hex", return_value="new"):
                payloads = []

                def owner(method, path, **kwargs):
                    if path == LIST:
                        return self.inventory({**self.row, "app_id": "grok-bot", "native_link_mode": "grok_routine"})
                    if method == "POST":
                        self.assertEqual(path, PATH)
                        payloads.append(kwargs["payload"])
                        return {"event_id": "$owner"}
                    self.assertEqual(path, RICH_PATH)
                    messages = []
                    if payloads:
                        reply = {"id": "$bot", "sender": "dot", "kind": "text", "text": "MLAI-PILOT-new"}
                        if parent is not None:
                            reply["reply_to"] = parent
                        messages = [{"id": "$owner", "sender": "owner", "text": payloads[0]["text"]}, reply]
                    return {"messages": messages, "binding_revision": REVISION}

                guest = Mock(side_effect=[self.inventory(), None])
                args = ("grok-bot", COMMUNITY, INSTALL, owner, guest)
                if expected:
                    self.assertEqual(check(*args, send_probe=True), "routine_reply_observed_and_dm_hidden_from_guest")
                else:
                    with self.assertRaisesRegex(CheckFailed, "send and reply receipts"):
                        check(*args, send_probe=True)
                self.assertEqual(payloads[0], payloads[1])
                self.assertEqual(payloads[0]["binding_revision"], REVISION)
                self.assertIn("Use only reply_to_mlai_dm", payloads[0]["text"])
                self.assertNotIn("no tools", payloads[0]["text"])
                self.assertEqual(guest.call_args_list, [call("GET", LIST), call("GET", RICH_PATH, expected=404)])

    def test_missing_or_changed_revision_prevents_success(self):
        for bad in (None, {}, "", "invalid"):
            with self.subTest(bad=bad), self.assertRaisesRegex(CheckFailed, "valid binding revision"):
                self.owner.side_effect = [self.inventory(self.row), {"messages": [], "binding_revision": bad}]
                self.run_check(send_probe=True)
        self.guest.assert_not_called()
        self.owner.side_effect = [self.inventory(self.row), {"messages": [], "binding_revision": REVISION},
                                  {"event_id": "$sent"}, {"event_id": "$sent"},
                                  {"messages": [], "binding_revision": "b" * 64}]
        with self.assertRaisesRegex(CheckFailed, "binding changed"):
            self.run_check(send_probe=True)

    def test_stale_reversed_duplicate_and_local_replies_do_not_pass(self):
        sent = {"id": "$sent", "sender": "owner", "text": "Reply with exactly MLAI-PILOT-t. Please use no tools."}
        reply = {"id": "$new", "sender": "dot", "text": "MLAI-PILOT-t", "kind": "text"}
        for previous, messages in [([reply], [sent, reply]), ([], [reply, sent]), ([], [sent, reply, reply]),
                                   ([], [sent, {**reply, "sender": "owner"}]), ([], [sent, {**reply, "id": "$sent"}]),
                                   ([], [sent, {**reply, "choices": [{"id": "confirm"}]}])]:
            with self.subTest(previous=previous, messages=messages), self.assertRaises(CheckFailed), \
                    patch("scripts.check_direct_agent_pilot.secrets.token_hex", return_value="t"), \
                    patch("scripts.check_direct_agent_pilot.time.monotonic", side_effect=[0, 0, 1, 2]), \
                    patch("scripts.check_direct_agent_pilot.time.sleep"):
                self.owner.side_effect = [self.inventory(self.row), {"messages": previous, "binding_revision": REVISION}, {"event_id": "$sent"},
                                          {"event_id": "$sent"}, {"messages": messages, "binding_revision": REVISION}]
                self.guest.side_effect = [self.inventory(), None]
                self.run_check(send_probe=True, timeout=1)

    def test_different_retry_receipt_aborts(self):
        self.owner.side_effect = [self.inventory(self.row), {"messages": [], "binding_revision": REVISION}, {"event_id": "$one"}, {"event_id": "$two"}]
        with self.assertRaisesRegex(CheckFailed, "different receipt"):
            self.run_check(send_probe=True)


    @patch.dict("os.environ", {"MLAI_PILOT_FIXTURE_ID": "private-qa-run-abcdef",
                              "MLAI_PILOT_GMAIL_CODE": "a" * 32, "MLAI_PILOT_CALENDAR_CODE": "b" * 32})
    @patch("scripts.check_direct_agent_pilot.secrets.token_hex", return_value="random")
    def test_live_tool_mode_sends_once_and_verifies_each_secret_without_disclosing_it(self, _):
        request = {}

        def owner(method, path, **kwargs):
            if path == LIST:
                return self.inventory({**self.row, "app_id": "openai-dot"})
            if method == "POST":
                self.assertFalse(request)
                request.update(kwargs["payload"])
                return {"event_id": "$tool-request"}
            if not request:
                return {"messages": []}
            return {"messages": [{"id": "$tool-request", "sender": "owner", "text": request["text"]},
                                 {"id": "$tool-reply", "sender": "dot",
                                  "text": "MLAI-PILOT-random\nGMAIL " + "a" * 32 + "\nCALENDAR " + "b" * 32}]}

        report = check("openai-dot", COMMUNITY, INSTALL, owner, self.guest, verify_tools=True)
        self.assertEqual(report, {"state": "private_tool_fixtures_verified",
                                  "tools": {"gmail": "fixture_code_verified", "calendar": "fixture_code_verified"},
                                  "provider_audit": "not_checked"})
        for value in ("a" * 32, "b" * 32):
            self.assertNotIn(value, request["text"])
            self.assertNotIn(value, json.dumps(report))

    @patch.dict("os.environ", {"MLAI_PILOT_FIXTURE_ID": "private-qa-run-abcdef",
                              "MLAI_PILOT_GMAIL_CODE": "a" * 32, "MLAI_PILOT_CALENDAR_CODE": "b" * 32})
    def test_incomplete_lookups_report_per_tool_status_but_never_count_match_claims_as_proof(self):
        _, evidence = tool_challenge("marker", [])
        for gmail, calendar, gmail_status, calendar_status in (
                ("c" * 32, "b" * 32, "fixture_code_mismatch", "fixture_code_verified"),
                ("b" * 32, "a" * 32, "fixture_code_mismatch", "fixture_code_mismatch"),
                ("NO_MATCH", "TOOL_UNAVAILABLE", "agent_reported_no_match", "agent_reported_tool_unavailable")):
            result = evidence(f"marker\nGMAIL {gmail}\nCALENDAR {calendar}")
            self.assertEqual(result["state"], "private_tool_fixtures_incomplete")
            self.assertEqual(result["tools"], {"gmail": gmail_status, "calendar": calendar_status})
        for malformed in ("GMAIL MATCH / CALENDAR MATCH", "other\nGMAIL " + "a" * 32 + "\nCALENDAR " + "b" * 32,
                          "marker\nGMAIL " + "a" * 32 + "\nCALENDAR " + "b" * 32 + "\nprivate text"):
            self.assertIsNone(evidence(malformed))

    @patch.dict("os.environ", {"MLAI_PILOT_FIXTURE_ID": "private-qa-run-abcdef",
                              "MLAI_PILOT_GMAIL_CODE": "a" * 32, "MLAI_PILOT_CALENDAR_CODE": "b" * 32})
    def test_old_or_leaked_fixture_and_missing_or_invalid_secrets_never_send_tool_request(self):
        for entry in ("Earlier answer " + "A" * 32, "MLAI-QA-CALENDAR-private-qa-run-abcdef"):
            with self.subTest(entry=entry), self.assertRaises(Prerequisite):
                tool_challenge("marker", [{"text": entry}])
        for change in ({"MLAI_PILOT_GMAIL_CODE": ""}, {"MLAI_PILOT_GMAIL_CODE": "b" * 32},
                       {"MLAI_PILOT_FIXTURE_ID": "a" * 32}, {"MLAI_PILOT_FIXTURE_ID": "subject with extra words"}):
            with self.subTest(change=change), patch.dict("os.environ", change), self.assertRaises(Prerequisite):
                tool_challenge("marker", [])
        self.owner.side_effect = [self.inventory({**self.row, "app_id": "openai-dot"}), {"messages": []}]
        self.guest.side_effect = [self.inventory({**self.row, "app_id": "openai-dot"})]
        with self.assertRaisesRegex(CheckFailed, "guest inventory"):
            check("openai-dot", COMMUNITY, INSTALL, self.owner, self.guest, verify_tools=True)
        self.assertTrue(all(c.args[0] == "GET" for c in self.owner.call_args_list))

    def test_tool_mode_is_private_dot_only_and_cannot_be_combined_with_the_echo(self):
        for provider, echo in (("openai-dot", True), ("grok-bot", False), ("meta-muse", False)):
            with self.subTest(provider=provider, echo=echo), self.assertRaises(CheckFailed):
                check(provider, COMMUNITY, INSTALL, self.owner, self.guest, verify_tools=True, send_probe=echo)
        self.owner.assert_not_called()

    @patch("sys.argv", ["probe", "openai-dot", "--community", COMMUNITY, "--installation", INSTALL, "--verify-tools"])
    @patch("scripts.check_direct_agent_pilot.client")
    @patch("scripts.check_direct_agent_pilot.check", return_value={"state": "private_tool_fixtures_incomplete",
                                                                 "tools": {"gmail": "fixture_code_mismatch"}})
    def test_tool_cli_partial_evidence_exits_nonzero(self, _check, _client):
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(main(), 1)
            self.assertEqual(json.loads(output.getvalue())["tools"], {"gmail": "fixture_code_mismatch"})

    def test_api_origin_is_https_only(self):
        self.assertEqual(api_host("https://qa.mlai.au:8443"), "qa.mlai.au:8443")
        for url in ("http://example.test", "https://test/a", "https://u:p@test", "https://a/?",
                    "https://test#x", "https://a\\@b", "https://test:bad"):
            with self.subTest(url=url), self.assertRaises(CheckFailed):
                api_host(url)

    @patch.dict("os.environ", {"MLAI_PILOT_OWNER_ACCESS_TOKEN": "dedicated", "MLAI_PILOT_OWNER_PUBLIC_KEY": "a" * 64})
    @patch("scripts.check_direct_agent_pilot.http.client.HTTPSConnection")
    def test_http_errors_and_redirects_do_not_forward_tokens_or_print_response_data(self, connect):
        call = client("qa.mlai.au", "OWNER")
        conn = connect.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        for status in (302, 401, 403, 500):
            response.status = status
            with self.subTest(status=status), self.assertRaisesRegex(CheckFailed, f"HTTP {status}"):
                call("GET", PATH, expected=404)
        self.assertEqual(connect.call_count, 4)
        response.read.assert_not_called()
        response.status = 200
        response.read.return_value = json.dumps({"messages": []}).encode()
        self.assertEqual(call("GET", PATH), {"messages": []})
        conn.close.assert_called()
