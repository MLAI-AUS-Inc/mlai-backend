"""Following a "Draft with <agent>" request with the page closed, on a real database."""
from datetime import date, timedelta
from types import SimpleNamespace as Obj
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound

from agent_runtime import dot_matrix, dot_reply
from agent_runtime.models import AgentInstallation
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from organizations.models import Organization
from startup_updates import agent_requests, pulse_notifications
from startup_updates.mcp import chat_reply, draft_task
from startup_updates.models import MonthlyUpdateDraft, PulseAgentRequest, StartupProfile, UserStartupBinding

MONTH = date(2026, 10, 1)


def answer(code, summary="We signed two cafes."):
    return dot_reply.Reply(f"[[MLAI-DRAFT {code}]]\n[[SECTION summary]]\n{summary}\n[[SECTION highlights]]\n- Signed Bean There\n"
        f"[[SECTION sources]]\nGmail | Bean There contract\n[[SECTION coverageNotes]]\nGmail: searched\n[[END {code}]]", None)


@override_settings(PULSE_AGENT_CHAT_REPLY_SAVE_ENABLED=True, PULSE_RUN_NOTIFICATIONS_ENABLED=True)
class AgentRequestDatabaseTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="pulse-founder@example.invalid", password="synthetic")
        self.organization = Organization.objects.create(name="Pulse synthetic", domain="pulse.example.invalid")
        profile = VibeRaisingProfile.objects.create(user=self.user, role="founder")
        self.company = VibeRaisingCompany.objects.create(profile=profile, organization=self.organization, name="Pulse synthetic",
            domain=self.organization.domain)
        StartupProfile.objects.create(organization=self.organization, reporting_timezone="Australia/Melbourne")
        UserStartupBinding.objects.create(user=self.user, organization=self.organization, role="founder")
        binding = dot_matrix.Binding("https://matrix.invalid", str(uuid4()), "!dot:matrix.invalid", "@human:matrix.invalid",
            "@dot:matrix.invalid", 2000, "synthetic-token")
        room = patch.object(chat_reply, "recorded_room", return_value=(Obj(name="Maek"), binding))
        reply = patch.object(dot_reply, "read_after")
        self.room, self.reply = room.start(), reply.start()
        self.addCleanup(room.stop)
        self.addCleanup(reply.stop)
        self.installation = AgentInstallation.objects.create(owner=self.user, app_id="openai-dot", name="Maek")

    def press(self, **changes):
        values = {"request_id": str(uuid4()), "user": self.user, "company": self.company, "installation": self.installation, "app_id": "openai-dot",
            "channel_id": str(uuid4()), "binding_revision": "a" * 64, "event_id": "$request", "scope": "own_apps", "month": MONTH,
            "update_id": None, "revision_id": None, **changes}
        with patch.object(agent_requests, "_start_chart"):
            row = agent_requests.record(**values)
        return self.due(row)

    def due(self, row, **changes):
        PulseAgentRequest.objects.filter(pk=row.pk).update(next_check_at=timezone.now() - timedelta(seconds=1), **changes)
        row.refresh_from_db()
        return row

    def test_a_reply_is_saved_once_with_no_page_open_and_announced(self):
        row = self.press()
        self.reply.return_value = answer(draft_task.reply_code(str(row.pk)))
        self.assertEqual(agent_requests.dispatch(), 1)
        row.refresh_from_db()
        draft = MonthlyUpdateDraft.objects.get(organization=self.organization)
        self.assertEqual((row.state, row.saved_update_id, row.lease_token), ("saved", draft.pk, None))
        self.assertEqual(draft.current_revision.structured_memo["highlights"], ["Signed Bean There"])
        self.assertIsNone(draft.published_at)
        self.assertEqual(agent_requests.dispatch(), 0)
        # The open page finds the same save instead of making another.
        again = chat_reply.follow(user=self.user, company=self.company, ticket=chat_reply.ticket_for(row), room=self.room)
        self.assertEqual((again["state"], again["updateId"]), ("saved", draft.pk))
        self.assertEqual(MonthlyUpdateDraft.objects.count(), 1)
        self.assertEqual(pulse_notifications.enqueue()["created"], 2)
        self.assertEqual(pulse_notifications.enqueue()["created"], 0)
        user, company = pulse_notifications.recipient(row)
        self.assertEqual((user, company), (self.user, self.company))
        self.assertIn(f"update_id={draft.pk}", pulse_notifications.pulse_link(row, company, "ready"))

    def test_waiting_requests_are_checked_later_and_end_at_the_deadline(self):
        row = self.press()
        self.reply.return_value = dot_reply.Reply("Looking now.", None)
        agent_requests.dispatch()
        row.refresh_from_db()
        self.assertEqual((row.state, row.lease_token), ("waiting", None))
        self.assertGreater(row.next_check_at, timezone.now())
        self.assertEqual(agent_requests.dispatch(), 0)
        self.due(row, deadline_at=timezone.now() - timedelta(seconds=1))
        self.reply.side_effect = dot_matrix.BridgeUnavailable()
        agent_requests.dispatch()
        row.refresh_from_db()
        self.assertEqual((row.state, row.code), ("expired", "no_reply"))
        self.assertIn("Maek", row.reason)

    def test_a_lost_connection_asks_the_founder_and_recovers(self):
        row = self.press()
        self.room.side_effect = NotFound()
        agent_requests.dispatch()
        row.refresh_from_db()
        self.assertEqual((row.state, row.code), ("needs_you", "disconnected"))
        self.assertEqual(pulse_notifications.outcome(row), "attention")
        self.room.side_effect = None
        self.reply.return_value = answer(draft_task.reply_code(str(row.pk)))
        self.due(row)
        agent_requests.dispatch()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason), ("saved", ""))

    def test_a_replaced_connection_ends_the_request(self):
        row = self.press()
        self.room.side_effect = dot_matrix.BindingChanged()
        agent_requests.dispatch()
        row.refresh_from_db()
        self.assertEqual((row.state, row.code), ("unreadable", "connection_changed"))

    def test_asking_again_replaces_the_open_request_and_a_repeat_does_not(self):
        first = self.press()
        second = self.press(request_id=str(uuid4()))
        first.refresh_from_db()
        self.assertEqual(first.state, "superseded")
        self.press(request_id=str(second.pk))
        second.refresh_from_db()
        self.assertEqual(second.state, "waiting")
        self.assertEqual(agent_requests.latest(user=self.user, company=self.company, month=MONTH), second)
        self.assertIsNone(agent_requests.latest(user=self.user, company=self.company, month=date(2026, 9, 1)))

    def test_founder_edits_stay_and_the_agents_draft_is_saved_beside_them(self):
        row = self.press()
        self.reply.return_value = answer(draft_task.reply_code(str(row.pk)))
        agent_requests.dispatch()
        mine = MonthlyUpdateDraft.objects.get(organization=self.organization)
        late = self.press(update_id=mine.pk, revision_id=mine.current_revision_id + 1000)
        self.reply.return_value = answer(draft_task.reply_code(str(late.pk)), "The newer agent draft.")
        agent_requests.dispatch()
        late.refresh_from_db()
        mine.refresh_from_db()
        self.assertEqual((late.state, late.code), ("saved", "separate"))
        self.assertNotEqual(late.saved_update_id, mine.pk)
        self.assertEqual(mine.structured_memo["summary"], "We signed two cafes.")

    def test_deleting_startup_data_ends_open_requests(self):
        from startup_updates.data_deletion import delete_startup_data_for_organization
        self.press()
        delete_startup_data_for_organization(organization=self.organization, requested_by_user_id=self.user.pk)
        self.assertFalse(PulseAgentRequest.objects.exists())

