"""Pulse "Use <agent>": MLAI sends the request to the founder's Dot and saves its chat reply.

Database-free. The Dot room, the ORM boundary and the transaction are faked;
the parser, validation, save core and views run for real.
"""
import copy
from contextlib import ExitStack, nullcontext
from datetime import date, datetime, timezone as datetime_timezone
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID, uuid4

from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_runtime import dot_matrix, dot_reply
from community_chat.startups import agent_connections
from startup_updates import agent_requests
from startup_updates.mcp import chat_reply, draft_task, tools
from startup_updates.models import PulseAgentRequest
from .test_pulse_own_ai import Drafts, account
from .test_startup_mcp import COMPANY_ID, SETTINGS

ON = {**SETTINGS, "MLAI_MCP_ENABLED": True, "PULSE_AGENT_CHAT_REPLY_SAVE_ENABLED": True}
NOW = datetime(2026, 10, 20, 4, 0, tzinfo=datetime_timezone.utc)
INSTALLATION = "5b0c1f43-2d5e-4c33-9a0e-6f4d8f0e1a11"
CHANNEL = "9ff24666-30c0-4b13-a245-e0abe72d35ef"
KEY = "a" * 64
PROFILE = Obj(reporting_timezone="Australia/Melbourne", short_description="Synthetic test startup that helps cafes",
    stage="Idea", problem_solved="Cafes waste milk", target_audience="Independent cafes")


def reply_text(code, *, sections=None, end=True):
    sections = sections if sections is not None else (
        "[[SECTION summary]]\nWe signed two cafes.\n"
        "[[SECTION highlights]]\n- Signed Bean There\n- Shipped the milk tracker\n"
        "[[SECTION asks]]\n1. Intros to cafe owners in Fitzroy\n"
        "[[SECTION sources]]\nLinear | Milk tracker shipped | https://linear.app/x/1 | 2026-10-03T10:00:00+11:00\n"
        "Gmail | Bean There contract | not a link | yesterday\n"
        "[[SECTION coverageNotes]]\nSearched Linear and Gmail only.\n")
    return f"Here is your draft.\n**[[MLAI-DRAFT {code}]]**\n{sections}" + (f"**[[END {code}]]**" if end else "")


class ParserTests(SimpleTestCase):
    code = "1A2B3C4D"

    def args(self, text, **identity):
        return chat_reply.arguments_for(chat_reply.parse(chat_reply.draft_block(text, self.code)),
            company_id=COMPANY_ID, month="2026-10", request_id=str(uuid4()), **identity)

    def test_good_reply_becomes_save_narrative_draft_arguments(self):
        arguments = self.args(reply_text(self.code), update_id=41, expected_revision=507)
        self.assertEqual(arguments["narrative"], {"summary": "We signed two cafes.",
            "highlights": "Signed Bean There\nShipped the milk tracker", "asks": "Intros to cafe owners in Fitzroy"})
        self.assertEqual(arguments["sources"], [
            {"provider": "Linear", "title": "Milk tracker shipped", "url": "https://linear.app/x/1", "occurredAt": "2026-10-03T10:00:00+11:00"},
            {"provider": "Gmail", "title": "Bean There contract"}])
        self.assertEqual(arguments["coverageNotes"], "Searched Linear and Gmail only.")
        self.assertEqual((arguments["updateId"], arguments["expectedRevision"]), (41, 507))
        tools.validate_save(arguments)

    def test_template_placeholders_count_as_empty(self):
        text = reply_text(self.code, sections="[[SECTION summary]]\nDone.\n[[SECTION learnings]]\n<one bullet per line>\n")
        self.assertEqual(self.args(text)["narrative"], {"summary": "Done."})

    def test_escaped_markdown_markers_are_read(self):
        text = reply_text(self.code).replace("[[", "\\[\\[").replace("]]", "\\]\\]")
        self.assertEqual(self.args(text)["narrative"]["summary"], "We signed two cafes.")

    def test_missing_end_marker_means_still_writing(self):
        self.assertIsNone(chat_reply.draft_block(reply_text(self.code, end=False), self.code))
        # Another request's markers never end this one.
        self.assertIsNone(chat_reply.draft_block(reply_text("FFFFFFFF"), self.code))

    def test_truncated_or_malformed_replies_are_unreadable_with_a_reason(self):
        cases = {
            "no_start": f"[[SECTION summary]] x [[END {self.code}]]",
            "no_sections": f"[[MLAI-DRAFT {self.code}]] just prose [[END {self.code}]]",
            "no_summary": reply_text(self.code, sections="[[SECTION highlights]]\n- one\n"),
            "unknown_section": reply_text(self.code, sections="[[SECTION summary]]\nok\n[[SECTION revenue]]\n$40k\n"),
            "duplicate_section": reply_text(self.code, sections="[[SECTION summary]]\na\n[[SECTION summary]]\nb\n"),
            "bad_source": reply_text(self.code, sections="[[SECTION summary]]\na\n[[SECTION sources]]\njust a title\n"),
            "invalid": reply_text(self.code, sections="[[SECTION summary]]\n" + "x" * 20001 + "\n"),
        }
        for code, text in cases.items():
            with self.subTest(code=code), self.assertRaises(chat_reply.Unreadable) as caught:
                self.args(text)
            self.assertEqual(caught.exception.code, code)
            self.assertTrue(caught.exception.reason.endswith("."))

    def test_financial_sections_are_refused(self):
        for name in ("metrics", "revenue", "financial_performance", "cash"):
            with self.subTest(name=name), self.assertRaises(chat_reply.Unreadable):
                self.args(reply_text(self.code, sections=f"[[SECTION summary]]\nok\n[[SECTION {name}]]\n1\n"))


@override_settings(**ON)
class ChatRequestTests(SimpleTestCase):
    company = Obj(pk=UUID(COMPANY_ID), name="Example Startup", organization=Obj(pk=8, domain="example.test"))

    def task(self, profile=PROFILE, **changes):
        return draft_task.build_chat_task(company=self.company, profile=profile, month="2026-10",
            zone=draft_task.zone_for("Australia/Melbourne"), now=NOW, request_id="0b8e5d3c-7f0d-4c55-8d2c-2a7f2f1e7c11", **changes)

    def test_tools_come_first_and_the_reply_format_follows(self):
        task = self.task()
        prompt = task["prompt"]
        self.assertEqual(task["code"], draft_task.reply_code(task["requestId"]))
        self.assertLess(prompt.index("save_narrative_draft"), prompt.index("[[MLAI-DRAFT"))
        self.assertIn(f"[[MLAI-DRAFT {task['code']}]]", prompt)
        self.assertIn(f"[[END {task['code']}]]", prompt)
        for name in chat_reply.SECTION_ORDER:
            self.assertIn(f"[[SECTION {name}]]", prompt)
        self.assertIn("Cafes waste milk", prompt)
        self.assertIn(tools.WRITING_RULES[0], prompt)
        self.assertLessEqual(len(prompt.encode()), draft_task.CHAT_SEND_LIMIT)
        self.assertFalse(prompt.lstrip().startswith("!"))

    def test_own_apps_request_fits_with_the_longest_profile_and_notes(self):
        huge = Obj(short_description="é" * 5000, problem_solved="ü" * 5000, target_audience="ß" * 5000)
        review = {"notes": "n" * 4000, "files": []}
        prompt = self.task(profile=huge, update=Obj(pk=41), expected_revision=507, review=review, scope="own_apps")["prompt"]
        self.assertLessEqual(len(prompt.encode()), draft_task.CHAT_SEND_LIMIT)
        for kept in ("Search your own connected apps", "Do not send messages", "one line for every app", "n" * 4000, '"expectedRevision": 507'):
            self.assertIn(kept, prompt)

    def test_the_largest_profile_still_fits_the_send_cap(self):
        huge = Obj(short_description="é" * 5000, problem_solved="ü" * 5000, target_audience="ß" * 5000)
        prompt = self.task(profile=huge, update=Obj(pk=41), expected_revision=507)["prompt"]
        self.assertLessEqual(len(prompt.encode()), draft_task.CHAT_SEND_LIMIT)
        self.assertIn("…", prompt)
        self.assertLessEqual(len(self.task(profile=None)["prompt"].encode()), draft_task.CHAT_SEND_LIMIT)


def recorded(*, request_id, user, company, installation, update_id, revision_id, **fields):
    """agent_requests.record without a database: the same row, unsaved."""
    return PulseAgentRequest(id=UUID(request_id), user_id=user.pk, company_id=company.pk, installation_id=installation.pk,
        agent_name=installation.name, base_update_id=update_id, base_revision_id=revision_id, **fields)


def binding():
    return dot_matrix.Binding("https://matrix.invalid", CHANNEL, "!dot:matrix.invalid", "@human:matrix.invalid",
        "@dot:matrix.invalid", 2000, "synthetic-token")


@override_settings(**ON)
class StatusTests(SimpleTestCase):
    """status(): MCP save wins, then waiting / needs_you / unreadable / saved from the reply."""

    def setUp(self):
        self.user, _ = account()
        self.company = Obj(pk=UUID(COMPANY_ID), name="Example Startup", organization=Obj(pk=8, domain="example.test", startup_profile=None),
            membership_policy=0)
        self.installation = Obj(pk=UUID(INSTALLATION), name="Maek")
        self.request_id = str(uuid4())
        self.code = draft_task.reply_code(self.request_id)
        self.ticket = {"u": self.user.pk, "c": COMPANY_ID, "i": INSTALLATION, "ch": CHANNEL, "r": self.request_id,
            "e": "$request", "m": "2026-10", "up": None, "x": None, "k": self.code}
        self.drafts = Drafts()
        self.audits = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.found = stack.enter_context(patch.object(chat_reply, "find_request", return_value=None))
        self.room = stack.enter_context(patch.object(chat_reply, "owner_room", return_value=(self.installation, binding())))
        self.reply = stack.enter_context(patch.object(dot_reply, "read_after"))
        stack.enter_context(patch.object(chat_reply.transaction, "atomic", return_value=nullcontext()))
        stack.enter_context(patch("django.contrib.auth.get_user_model"))
        stack.enter_context(patch("startup_updates.mcp.oauth.company_for", return_value=self.company))
        stack.enter_context(patch("agent_runtime.runtime.audit", side_effect=lambda kind, **meta: self.audits.append((kind, meta))))
        self.pressed = stack.enter_context(patch.object(agent_requests, "own_apps_request", return_value=None))
        self.chart = stack.enter_context(patch.object(agent_requests, "chart_for", return_value=(None, None)))
        self.noted = stack.enter_context(patch.object(agent_requests, "note"))
        stack.enter_context(patch.object(tools.timezone, "now", return_value=NOW))
        profiles = stack.enter_context(patch.object(tools.StartupProfile, "objects"))
        profiles.filter.return_value.first.return_value = PROFILE
        stack.enter_context(patch.object(tools.MonthlyUpdateDraft, "objects", self.drafts))
        stack.enter_context(patch.object(tools, "resolve_update", side_effect=self.resolve_update))
        stack.enter_context(patch.object(tools, "capture_snapshot", return_value=Obj(payload={})))
        stack.enter_context(patch.object(tools, "save_revision", side_effect=self.save_revision))

    def resolve_update(self, organization, *, month, creation_key=None, update_date=None, update_id=None):
        for row in self.drafts.rows:
            if row.creation_key == creation_key:
                return row, False
        draft = Obj(pk=40 + len(self.drafts.rows), month=month, status="draft", title="", structured_memo={}, creation_key=creation_key,
            current_revision=None, current_revision_id=None, published_revision_id=None, published_at=None,
            groundedness_status="pending", updated_at=NOW, run=None, refresh_from_db=MagicMock(), save=MagicMock(), revisions=MagicMock())
        draft.revisions.filter.return_value.order_by.return_value.first.return_value = None
        self.drafts.rows.append(draft)
        return draft, True

    def save_revision(self, draft, memo, *, snapshot, audience, expected_revision, validation, financial_history_snapshot=None):
        number = (draft.current_revision_id or 500) + 1
        draft.current_revision = Obj(pk=number, content_hash=f"hash-{number}", structured_memo=copy.deepcopy(memo),
            validation=validation, snapshot=snapshot)
        draft.current_revision_id = number
        return draft.current_revision

    def status(self):
        return chat_reply.status(user=self.user, company=self.company, ticket=self.ticket, public_key=KEY)

    def test_exact_private_reply_for_all_three_non_dot_providers(self):
        from agent_runtime import grok_routine_link, grok_routine_transport, private_inbox_link, private_inbox_transport
        for app in ("grok-bot", "meta-muse", "claude-duet"):
            grok = app == "grok-bot"
            transport = grok_routine_transport if grok else private_inbox_transport
            room = (grok_routine_link.Binding(self.installation, None, CHANNEL, KEY, "bot", "", "", "")
                    if grok else private_inbox_link.Binding(self.installation, None, CHANNEL, KEY))
            self.ticket.update(app=app, binding=KEY, reviewed=True, r=str(uuid4()))
            self.room.return_value = self.installation, room
            with self.subTest(app=app), patch.object(transport, "read_reply", return_value=None) as read:
                self.assertEqual(self.status()["state"], "waiting")
                read.assert_called_with(room, "$request")
                read.return_value = "wrong request"
                self.assertEqual(self.status()["state"], "unreadable")
                read.return_value = reply_text(self.code)
                self.assertEqual(self.status()["state"], "unreadable")
                read.return_value = reply_text(self.code, sections="[[SECTION summary]] Covered.\n")
                self.assertEqual(self.status()["state"], "saved")
                self.assertIsNone(self.drafts.rows[-1].published_revision_id)
        self.reply.assert_not_called()

    def test_waiting_until_the_end_marker(self):
        self.reply.return_value = dot_reply.Reply(reply_text(self.code, end=False), None)
        self.assertEqual(self.status()["state"], "waiting")
        self.assertEqual(self.drafts.rows, [])

    def test_needs_you_when_the_dot_asks_or_hands_off(self):
        for blocked, words in (("approval", "asked you something"), ("handoff", "continue in ChatGPT"), ("task_failed", "waiting for you")):
            with self.subTest(blocked=blocked):
                self.reply.return_value = dot_reply.Reply("Let me check.", blocked)
                result = self.status()
                self.assertEqual((result["state"], result["code"]), ("needs_you", blocked))
                self.assertIn("Maek", result["reason"])
                self.assertIn(words, result["reason"])

    def test_complete_reply_saves_a_private_needs_review_draft_once(self):
        self.reply.return_value = dot_reply.Reply(reply_text(self.code), None)
        result = self.status()
        self.assertEqual((result["state"], result["via"], result["updateId"]), ("saved", "chat_reply", 40))
        draft = self.drafts.rows[0]
        memo = draft.current_revision.structured_memo
        self.assertEqual(memo["_agent_provenance"]["kind"], "agent_supplied")
        self.assertEqual((memo["_agent_provenance"]["client"], memo["_agent_provenance"]["via"]), ("Maek", "chat_reply"))
        self.assertEqual(draft.current_revision.validation["groundedness_status"], "needs_review")
        self.assertEqual(memo["highlights"], ["Signed Bean There", "Shipped the milk tracker"])
        self.assertIn(self.request_id, memo["_agent_requests"])
        # The own-AI bonus and the clients' watch read the same mark as an MCP save.
        from startup_updates.update_quality import written_with
        self.assertEqual(written_with(memo, has_run=False, source_providers=[]), ("own_ai", 15))
        self.assertEqual([kind for kind, _ in self.audits], ["pulse_chat_reply_saved"])
        # A second poll of the same reply replays the receipt; nothing new is saved.
        self.assertEqual(self.status()["updateId"], 40)
        self.assertEqual(draft.current_revision_id, 501)

    def test_mcp_save_already_made_is_never_overwritten(self):
        saved = Obj(pk=55, current_revision_id=900, current_revision=Obj(structured_memo={"_agent_provenance": {"kind": "agent_supplied"}}))
        self.found.return_value = saved
        self.reply.return_value = dot_reply.Reply(reply_text(self.code), None)
        self.assertEqual(self.status(), {"state": "saved", "updateId": 55, "revisionId": 900, "via": "mcp", "reason": None, "code": None})
        self.room.assert_not_called()
        self.reply.assert_not_called()
        self.assertEqual(self.drafts.rows, [])

    def test_receipt_from_the_dots_own_save_wins_over_the_reply(self):
        # The Dot saved (same requestId) between the lookup and the save.
        draft, _ = self.resolve_update(None, month=date(2026, 10, 1), creation_key=self.request_id)
        draft.structured_memo = {"_agent_requests": {self.request_id: {"hash": "other", "user_id": self.user.pk}}}
        self.reply.return_value = dot_reply.Reply(reply_text(self.code), None)
        result = self.status()
        self.assertEqual((result["state"], result["via"]), ("saved", "mcp"))
        self.assertIsNone(draft.current_revision)

    def test_unreadable_replies(self):
        self.reply.return_value = dot_reply.Reply(reply_text(self.code, sections="[[SECTION metrics]]\n$1\n"), None)
        result = self.status()
        self.assertEqual((result["state"], result["code"]), ("unreadable", "unknown_section"))
        self.reply.side_effect = dot_reply.ReplyTooLong()
        self.assertEqual(self.status()["code"], "too_long")
        self.reply.side_effect = dot_reply.RequestMissing()
        self.assertEqual(self.status()["code"], "request_missing")
        self.assertEqual(self.drafts.rows, [])

    def test_founder_edits_since_the_request_are_kept(self):
        draft, _ = self.resolve_update(None, month=date(2026, 10, 1))
        draft.current_revision_id = 700
        draft.current_revision = Obj(pk=700, structured_memo={}, validation={}, snapshot={})
        self.ticket.update(up=draft.pk, x=699)
        self.reply.return_value = dot_reply.Reply(reply_text(self.code), None)
        result = self.status()
        self.assertEqual((result["state"], result["code"]), ("unreadable", "edited_since"))
        self.assertEqual(draft.current_revision_id, 700)

    def own_apps(self):
        self.ticket.update(s="own_apps", reviewed=True)
        self.pressed.return_value = PulseAgentRequest(scope="own_apps")

    def test_own_apps_reply_keeps_its_app_sources(self):
        self.own_apps()
        self.reply.return_value = dot_reply.Reply(reply_text(self.code), None)
        self.assertEqual(self.status()["state"], "saved")
        memo = self.drafts.rows[0].current_revision.structured_memo
        self.assertEqual([source["provider"] for source in memo["_agent_sources"]], ["Linear", "Gmail"])
        self.assertEqual(self.noted.call_args.args[1]["state"], "saved")

    def test_a_reply_without_app_findings_never_replaces_a_draft(self):
        self.own_apps()
        for sections in ("[[SECTION summary]]\nNo activity supplied.\n",
                "[[SECTION summary]]\nNo activity supplied.\n[[SECTION sources]]\nfounder | Brief\n"):
            with self.subTest(sections=sections):
                self.reply.return_value = dot_reply.Reply(reply_text(self.code, sections=sections), None)
                result = self.status()
                self.assertEqual((result["state"], result["code"]), ("unreadable", "thin"))
                self.assertIn("ChatGPT", result["reason"])
        self.assertEqual(self.drafts.rows, [])

    def existing(self, memo):
        draft, _ = self.resolve_update(None, month=date(2026, 10, 1))
        draft.current_revision_id = 700
        draft.current_revision = Obj(pk=700, structured_memo=memo, validation={"groundedness_status": "passed"}, snapshot=Obj(payload={}))
        return draft

    def test_a_full_reply_replaces_every_section_and_takes_the_new_chart(self):
        self.own_apps()
        draft = self.existing({"summary": "Old", "learnings": ["Old learning"], "operations": ["Old"], "startupOverview": "Mine",
            "custom_title": "Kept"})
        self.ticket.update(up=draft.pk, x=700)
        evidence = Obj(pk=3)
        self.chart.return_value = ({"enabled": True, "shareAmounts": False}, evidence)
        self.reply.return_value = dot_reply.Reply(reply_text(self.code), None)
        with patch.object(tools, "save_revision", side_effect=self.save_revision) as save:
            self.assertEqual(self.status()["updateId"], draft.pk)
        self.assertIs(save.call_args.kwargs["financial_history_snapshot"], evidence)
        memo = draft.current_revision.structured_memo
        self.assertEqual((memo["summary"], memo["startupOverview"], memo["custom_title"]), ("We signed two cafes.", "Mine", "Kept"))
        self.assertNotIn("learnings", memo)
        self.assertNotIn("operations", memo)

    def test_own_apps_draft_is_saved_beside_founder_edits(self):
        self.own_apps()
        draft = self.existing({"summary": "My newer words"})
        self.ticket.update(up=draft.pk, x=699)
        self.reply.return_value = dot_reply.Reply(reply_text(self.code), None)
        result = self.status()
        self.assertEqual((result["state"], result["code"]), ("saved", "separate"))
        self.assertNotEqual(result["updateId"], draft.pk)
        self.assertIn("kept yours", result["reason"])
        self.assertEqual((draft.current_revision_id, draft.current_revision.structured_memo["summary"]), (700, "My newer words"))

    def test_amounts_in_the_text_are_flagged_for_review(self):
        for text, flagged in (("We ended with a $4,200 loss.", True), ("Cash is AUD 12k.", True), ("We hosted 40 founders in 2026.", False)):
            with self.subTest(text=text):
                self.assertEqual(bool(tools.MONEY.search(text)), flagged)

    def test_bridge_outage_is_retryable(self):
        self.reply.side_effect = dot_matrix.BridgeUnavailable()
        with self.assertRaises(dot_matrix.BridgeUnavailable) as caught:
            self.status()
        self.assertEqual(caught.exception.status_code, 503)


class OwnerRoomTests(SimpleTestCase):
    """Only the owner's own Dot, from a verified device, in its verified room."""

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True)
    def test_owner_device_and_room_checks(self):
        user, _ = account()
        installation = Obj(pk=UUID(INSTALLATION), name="Maek")
        with patch("agent_runtime.models.AgentInstallation.objects") as rows, \
                patch("agent_runtime.native_sources.current_device") as device, \
                patch("agent_runtime.dot_matrix.available_room", return_value=binding()) as room, \
                patch("agent_runtime.bridge_signin.require_connected") as connected:
            rows.filter.return_value.first.return_value = None
            with self.assertRaises(NotFound):  # someone else's Dot, or not a Dot
                chat_reply.owner_room(user, INSTALLATION, CHANNEL, KEY)
            self.assertEqual(rows.filter.call_args.kwargs, {"pk": UUID(INSTALLATION), "owner": user, "app_id": "openai-dot"})
            with self.assertRaises(NotFound):
                chat_reply.owner_room(user, "not-a-uuid", CHANNEL, KEY)
            rows.filter.return_value.first.return_value = installation
            for key in (None, "", "zz"):
                with self.subTest(key=key), self.assertRaises(PermissionDenied):
                    chat_reply.owner_room(user, INSTALLATION, CHANNEL, key)
            device.side_effect = PermissionDenied("Connect a verified MLAI Chat device first.")
            with self.assertRaises(PermissionDenied):
                chat_reply.owner_room(user, INSTALLATION, CHANNEL, KEY)
            device.side_effect = None
            self.assertEqual(chat_reply.owner_room(user, INSTALLATION, CHANNEL, KEY), (installation, room.return_value))
            device.assert_called_with(user, public_key=KEY)
            room.assert_called_with(installation, CHANNEL)
            connected.assert_called_with(installation)

    @override_settings(AGENT_RUNTIME_ENABLED=False)
    def test_native_access_off_refuses(self):
        user, _ = account()
        with self.assertRaises(PermissionDenied):
            chat_reply.owner_room(user, INSTALLATION, CHANNEL, KEY)


@override_settings(**ON)
class EndpointTests(SimpleTestCase):
    company = Obj(pk=UUID(COMPANY_ID), name="Example Startup", organization_id=8, organization=Obj(pk=8, domain="example.test"))

    def setUp(self):
        recording = patch.object(agent_requests, "record", side_effect=recorded)
        self.recorded = recording.start()
        self.addCleanup(recording.stop)

    def call(self, view, path, body):
        user, session = account()
        request = APIRequestFactory().post(f"/api/v1/community-chat/startups/{path}?company_id={COMPANY_ID}", body, format="json")
        force_authenticate(request, user=user, token=session)
        with patch("community_chat.startups.views.user_may_use_organization", return_value=True), \
             patch("community_chat.startups.views.get_object_or_404", return_value=self.company), \
                patch("community_chat.startups.views.companies_for_user"), \
                patch("startup_updates.models.StartupProfile.objects") as profiles, \
                patch("startup_updates.models.MonthlyUpdateDraft.objects", Drafts([])), \
                patch("django.utils.timezone.now", return_value=NOW):
            profiles.filter.return_value.first.return_value = PROFILE
            return view.as_view()(request)

    def send(self, body=None):
        return self.call(agent_connections.AgentDraftReplyView, "agent-draft-reply/",
            body or {"month": "2026-10", "installationId": INSTALLATION, "channelId": CHANNEL, "publicKey": KEY})

    @override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
                       PULSE_AGENT_APPS_DISABLED=["grok-bot"])
    def test_held_provider_cannot_receive_a_stale_review(self):
        with patch("agent_runtime.grok_routine_transport.send_text") as webhook:
            with self.assertRaises(NotFound):
                chat_reply.owner_room(account()[0], INSTALLATION, CHANNEL, KEY, app_id="grok-bot",
                                      binding_revision=KEY)
            webhook.assert_not_called()

    def test_reviewed_request_is_bounded_and_deduplicated(self):
        data = {"month": "2026-10", "installationId": INSTALLATION, "channelId": CHANNEL, "publicKey": KEY,
                "appId": "openai-dot", "bindingRevision": KEY, "expectedRevision": None,
                "review": {"nonce": str(uuid4()), "notes": "A reviewed note", "sources": {"gmail": 1}, "documents": []}}
        with patch.object(chat_reply, "owner_room", return_value=(Obj(pk=UUID(INSTALLATION), name="Dot"), binding())), \
                patch.object(dot_matrix, "send_text", return_value={"event_id": "$request"}) as send, \
                patch("agent_runtime.runtime.audit"):
            first, second = self.send(data), self.send(data)
            self.assertEqual(first.status_code, 202, first.data)
            self.assertEqual(first.data["requestId"], second.data["requestId"])
            self.assertIn("A reviewed note", first.data["prompt"])
            self.assertNotIn("save_narrative_draft", first.data["prompt"])
            self.assertNotIn("gmail", first.data["prompt"])
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
            self.assertEqual(self.send({**data, "expectedRevision": 29}).status_code, 409)
            self.assertEqual(self.send({**data, "bindingRevision": None}).status_code, 400)
            self.assertEqual(send.call_count, 2)

    def test_own_apps_request_asks_the_agent_to_search_and_is_recorded(self):
        data = {"month": "2026-10", "installationId": INSTALLATION, "channelId": CHANNEL, "publicKey": KEY,
                "appId": "openai-dot", "bindingRevision": KEY, "expectedRevision": None, "toolScope": "own_apps",
                "review": {"nonce": str(uuid4()), "notes": "Mention the milk tracker", "sources": {}, "documents": []}}
        with patch.object(chat_reply, "owner_room", return_value=(Obj(pk=UUID(INSTALLATION), name="Maek"), binding())), \
                patch.object(dot_matrix, "send_text", return_value={"event_id": "$request"}), patch("agent_runtime.runtime.audit"):
            response = self.send(data)
            narrower = self.send({key: value for key, value in data.items() if key != "toolScope"})
            self.assertEqual(self.send({**data, "toolScope": "everything"}).status_code, 400)
        self.assertEqual((response.status_code, response.data["toolScope"]), (202, "own_apps"), response.data)
        prompt = response.data["prompt"]
        self.assertIn("Search your own connected apps, read only", prompt)
        self.assertIn("save_narrative_draft", prompt)
        self.assertIn("Mention the milk tracker", prompt)
        self.assertNotIn("Do not use tools", prompt)
        self.assertEqual(self.recorded.call_args_list[0].kwargs["scope"], "own_apps")
        # An older client that showed the narrower promise keeps it, as its own request.
        self.assertIn("Do not use tools", narrower.data["prompt"])
        self.assertNotEqual(narrower.data["requestId"], response.data["requestId"])
        ticket = chat_reply.read_ticket(response.data["ticket"], user=account()[0], company=self.company)
        self.assertEqual((ticket["s"], ticket["e"], ticket["k"]),
            ("own_apps", "$request", draft_task.reply_code(response.data["requestId"])))

    def test_chat_only_connectors_are_told_the_owner_asked_for_their_apps(self):
        data = {"month": "2026-10", "installationId": INSTALLATION, "channelId": CHANNEL, "publicKey": KEY,
                "bindingRevision": KEY, "expectedRevision": None, "toolScope": "own_apps",
                "review": {"nonce": str(uuid4()), "notes": "", "sources": {}, "documents": []}}
        for app_id, expected in (("openai-dot", {}), ("claude-duet", {"owner_request": "monthly_update"})):
            transport = Obj(send_text=Mock(return_value={"event_id": "$request"}))
            with patch.object(chat_reply, "owner_room", return_value=(Obj(pk=UUID(INSTALLATION), name="Duet"), binding())), \
                    patch.object(chat_reply, "_transport", return_value=transport), patch("agent_runtime.runtime.audit"):
                self.assertEqual(self.send({**data, "appId": app_id}).status_code, 202)
                self.assertEqual(transport.send_text.call_args.kwargs, expected)
                # The narrower request never opens the owner's apps.
                self.send({**data, "appId": app_id, "toolScope": "brief_only"})
                self.assertEqual(transport.send_text.call_args.kwargs, {})

    def test_a_reloaded_page_gets_its_request_back(self):
        user, session = account()
        row = recorded(request_id=str(uuid4()), user=user, company=self.company, installation=Obj(pk=UUID(INSTALLATION), name="Maek"),
            update_id=None, revision_id=None, app_id="openai-dot", channel_id=CHANNEL, binding_revision=KEY, event_id="$request",
            scope="own_apps", month=date(2026, 10, 1))
        row.created_at = NOW
        request = APIRequestFactory().get(f"/api/v1/community-chat/startups/agent-draft-reply/?company_id={COMPANY_ID}&month=2026-10")
        force_authenticate(request, user=user, token=session)
        with patch("community_chat.startups.views.user_may_use_organization", return_value=True), \
             patch("community_chat.startups.views.get_object_or_404", return_value=self.company), \
                patch("community_chat.startups.views.companies_for_user"), patch.object(agent_requests, "latest", return_value=row) as latest:
            shown = agent_connections.AgentDraftReplyView.as_view()(request).data["request"]
            self.assertEqual((shown["state"], shown["agentName"], shown["month"]), ("waiting", "Maek", "2026-10"))
            self.assertEqual(chat_reply.read_ticket(shown["ticket"], user=user, company=self.company)["r"], str(row.pk))
            row.state, row.saved_update_id = "saved", 41
            shown = agent_connections.AgentDraftReplyView.as_view()(request).data["request"]
            self.assertEqual((shown["state"], shown["updateId"], shown["ticket"]), ("saved", 41, None))
        self.assertEqual(latest.call_args.kwargs["month"], date(2026, 10, 1))

    def test_flag_off_answers_404_so_clients_fall_back(self):
        with override_settings(PULSE_AGENT_CHAT_REPLY_SAVE_ENABLED=False):
            self.assertEqual(self.send().status_code, 404)
            self.assertEqual(self.call(agent_connections.AgentDraftReplyStatusView, "agent-draft-reply/status/", {"ticket": "x"}).status_code, 404)

    def test_send_goes_to_the_owners_room_and_returns_a_ticket(self):
        room = binding()
        sent = {}

        def send_text(target, text, transaction_id):
            sent.update(binding=target, text=text, transaction_id=transaction_id)
            return {"event_id": "$sent"}

        with patch.object(chat_reply, "owner_room", return_value=(Obj(pk=UUID(INSTALLATION), name="Maek"), room)) as owner, \
                patch.object(dot_matrix, "send_text", side_effect=send_text), patch("agent_runtime.runtime.audit") as audit:
            response = self.send()
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(owner.call_args.args[1:], (INSTALLATION, CHANNEL, KEY))
        self.assertIs(sent["binding"], room)
        self.assertEqual(sent["text"], response.data["prompt"])
        self.assertIn(f"[[MLAI-DRAFT {draft_task.reply_code(response.data['requestId'])}]]", sent["text"])
        self.assertEqual(response.data["agentName"], "Maek")
        self.assertEqual(audit.call_args.args[0], "pulse_chat_reply_requested")
        self.assertEqual(audit.call_args.kwargs["event_id"], "$sent")
        user, _ = account()
        ticket = chat_reply.read_ticket(response.data["ticket"], user=user, company=self.company)
        self.assertEqual((ticket["e"], ticket["r"], ticket["i"]), ("$sent", response.data["requestId"], INSTALLATION))

    def test_non_owner_and_unverified_device_are_refused_before_sending(self):
        for problem, status in ((NotFound("This agent is unavailable."), 404), (PermissionDenied("Use a verified MLAI Chat device."), 403)):
            with self.subTest(status=status), patch.object(chat_reply, "owner_room", side_effect=problem), \
                    patch.object(dot_matrix, "send_text") as send_text:
                self.assertEqual(self.send().status_code, status)
                send_text.assert_not_called()

    def test_status_refuses_a_ticket_for_another_account_or_startup(self):
        user, _ = account()
        other = Obj(pk=99)
        from django.core import signing
        forged = signing.dumps({"u": other.pk, "c": COMPANY_ID}, salt=chat_reply.TICKET_SALT, compress=True)
        with patch.object(chat_reply, "status") as status:
            self.assertEqual(self.call(agent_connections.AgentDraftReplyStatusView, "agent-draft-reply/status/",
                {"ticket": forged, "publicKey": KEY}).status_code, 404)
            self.assertEqual(self.call(agent_connections.AgentDraftReplyStatusView, "agent-draft-reply/status/",
                {"ticket": "tampered", "publicKey": KEY}).status_code, 400)
            status.assert_not_called()
            good = signing.dumps({"u": user.pk, "c": COMPANY_ID}, salt=chat_reply.TICKET_SALT, compress=True)
            status.return_value = {"state": "waiting"}
            response = self.call(agent_connections.AgentDraftReplyStatusView, "agent-draft-reply/status/", {"ticket": good, "publicKey": KEY})
        self.assertEqual((response.status_code, response.data), (200, {"state": "waiting"}))
        self.assertEqual(status.call_args.kwargs["public_key"], KEY)

    def test_routes_and_polling_budget(self):
        from django.urls import resolve
        self.assertIs(resolve("/api/v1/community-chat/startups/agent-draft-reply/").func.view_class, agent_connections.AgentDraftReplyView)
        self.assertIs(resolve("/api/v1/community-chat/startups/agent-draft-reply/status/").func.view_class,
            agent_connections.AgentDraftReplyStatusView)
        self.assertEqual(agent_connections.AgentDraftReplyStatusView.startup_throttle_scope.fget(None), "my_startup_poll")
