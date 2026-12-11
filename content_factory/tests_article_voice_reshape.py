"""Agent-reshaped articles: decisions, the Dot worker and the HTTP surface.

Only Matrix (the founder's Dot room) and the bridge sign-in state are faked.
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from agent_runtime import dot_matrix
from agent_runtime.models import AgentAuditEvent, AgentGrant, AgentInstallation
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun

from . import article_voice_reshape as reshape
from . import article_voice_reshape_worker as worker
from .models import ArticleVoiceReshape

KEY = "voice-reshape-test-key-0123456789"
DOT, HUMAN = "@dot:bridge.test", "@human:bridge.test"


def on(org_ids):
    return override_settings(ARTICLES_VOICE_RESHAPE_ENABLED=True,
                             ARTICLES_VOICE_RESHAPE_ORGANIZATION_IDS=[str(i) for i in org_ids],
                             CONTENT_FACTORY_VOICE_RESHAPE_KEY=KEY)


class FakeRoom:
    """A Dot room: events newest last, served backwards in pages like Synapse."""

    def __init__(self):
        self.events, self.counter = [], 0
        self.dot, self.human, self.room = DOT, HUMAN, "!room:bridge.test"

    def add(self, sender, content, kind="m.room.message"):
        self.counter += 1
        event = {"event_id": f"$e{self.counter}", "sender": sender, "type": kind, "room_id": self.room,
                 "origin_server_ts": 10_000 + self.counter, "content": content}
        self.events.append(event)
        return event

    def accepts(self, event):
        return isinstance(event, dict) and event.get("sender") in (DOT, HUMAN)

    def verify_room(self):
        return None

    def send(self, kind, txn, content):
        return {"event_id": self.add(HUMAN, content, kind)["event_id"]}

    def room_request(self, method, path, params=None, **kwargs):
        assert path == "messages"
        newest_first = list(reversed(self.events))
        start = int(params.get("from") or 0)
        limit = params["limit"]
        chunk = newest_first[start:start + limit]
        return {"chunk": chunk, "end": str(start + len(chunk))}

    def say(self, body):
        return self.add(DOT, {"msgtype": "m.text", "body": body})

    def edit(self, event, body):
        return self.add(DOT, {"msgtype": "m.text", "body": "* " + body,
                              "m.new_content": {"msgtype": "m.text", "body": body},
                              "m.relates_to": {"rel_type": "m.replace", "event_id": event["event_id"]}})


class VoiceReshapeTestCase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.founder = User.objects.create_user(email="founder@example.com", slack_id="UFOUNDER")
        self.other = User.objects.create_user(email="teammate@example.com", slack_id="UTEAM")
        self.org = Organization.objects.create(name="Startup", domain="startup.example")
        self.agent = AgentInstallation.objects.create(owner=self.founder, name="Maek", app_id="openai-dot")
        AgentGrant.objects.create(installation=self.agent, scopes=[], expires_at=timezone.now() + timedelta(days=30))
        self.run = ContentFactoryRun.objects.create(
            run_id="run-1", workflow="confirmed_topic", domain=self.org.domain, organization=self.org,
            status="running", run_request={"roo_points_requested_by_user_id": self.founder.pk})
        patches = [
            mock.patch("agent_runtime.bridge_signin.connection", return_value="connected"),
            mock.patch("founder_tools.services.user_may_use_organization", return_value=True),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def choose(self, installation=None, user=None):
        user = user or self.founder
        return reshape.save_choice(user=user, organization=self.org,
                                   installation_id=str(installation.pk) if installation else None, consent=True)

    def request(self, request_id="req-00001", paragraphs=None, run_id="run-1"):
        paragraphs = paragraphs or [{"key": "sections.a.paragraphs[0]", "text": "Roo wrote this first paragraph."},
                                    {"key": "sections.a.paragraphs[1]", "text": "Roo wrote this second one."}]
        return reshape.create_request(run_id, {"request_id": request_id, "paragraphs": paragraphs,
                                               "voice_brief": "Warm and direct."})


class DecisionTests(VoiceReshapeTestCase):
    """Every condition in the decision, one test each: no send without all of them."""

    def decline_reason(self):
        return self.request().reason

    def test_switch_off_declines(self):
        self.choose(self.agent)
        self.assertEqual(self.decline_reason(), "switched_off")

    def test_startup_not_allowlisted_declines(self):
        self.choose(self.agent)
        with on([self.org.pk + 1]):
            self.assertEqual(self.decline_reason(), "not_allowlisted")

    def test_star_allows_every_startup(self):
        self.assertTrue(reshape.organization_allowed(self.org.pk) is False)
        with on(["*"]):
            self.assertTrue(reshape.organization_allowed(self.org.pk))
            self.assertFalse(reshape.organization_allowed(None))

    def test_not_an_article_run_declines(self):
        self.choose(self.agent)
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(workflow="article_revision")
        with on([self.org.pk]):
            self.assertEqual(self.decline_reason(), "not_an_article")

    def test_run_not_running_declines(self):
        self.choose(self.agent)
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(status="completed")
        with on([self.org.pk]):
            self.assertEqual(self.decline_reason(), "run_not_running")

    def test_run_without_requester_declines(self):
        self.choose(self.agent)
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(run_request={})
        with on([self.org.pk]):
            self.assertEqual(self.decline_reason(), "no_requester")

    def test_roo_chosen_declines(self):
        self.choose(self.agent)
        self.choose(None)
        with on([self.org.pk]):
            self.assertEqual(self.decline_reason(), "roo_chosen")

    def test_no_choice_declines(self):
        with on([self.org.pk]):
            self.assertEqual(self.decline_reason(), "roo_chosen")

    def test_choice_without_consent_is_refused(self):
        with self.assertRaises(reshape.Refused):
            reshape.save_choice(user=self.founder, organization=self.org, installation_id=str(self.agent.pk), consent=False)

    def test_someone_elses_agent_cannot_be_chosen(self):
        with self.assertRaises(reshape.Refused):
            self.choose(self.agent, user=self.other)

    def test_teammate_run_does_not_use_founders_agent(self):
        self.choose(self.agent)
        ContentFactoryRun.objects.filter(pk=self.run.pk).update(run_request={"roo_points_requested_by_user_id": self.other.pk})
        with on([self.org.pk]):
            self.assertEqual(self.decline_reason(), "roo_chosen")

    def test_expired_grant_declines(self):
        self.choose(self.agent)
        AgentGrant.objects.filter(installation=self.agent).update(expires_at=timezone.now() - timedelta(minutes=1))
        with on([self.org.pk]):
            self.assertEqual(self.decline_reason(), "agent_unavailable")

    def test_signed_out_agent_declines(self):
        self.choose(self.agent)
        with on([self.org.pk]), mock.patch("agent_runtime.bridge_signin.connection", return_value="reconnect_required"):
            self.assertEqual(self.decline_reason(), "agent_signed_out")

    def test_non_member_declines(self):
        self.choose(self.agent)
        with on([self.org.pk]), mock.patch("founder_tools.services.user_may_use_organization", return_value=False):
            self.assertEqual(self.decline_reason(), "not_a_member")

    def test_one_request_per_agent_at_a_time(self):
        self.choose(self.agent)
        with on([self.org.pk]):
            self.assertEqual(self.request().state, "queued")
            ContentFactoryRun.objects.create(run_id="run-2", workflow="direct_generate", organization=self.org,
                                             status="running", run_request={"roo_points_requested_by_user_id": self.founder.pk})
            self.assertEqual(self.request("req-00002", run_id="run-2").reason, "agent_busy")

    def test_all_conditions_queue_numbered_parts(self):
        self.choose(self.agent)
        with on([self.org.pk]):
            row = self.request()
        self.assertEqual((row.state, row.agent_name, row.installation_id), ("queued", "Maek", self.agent.pk))
        self.assertEqual(len(row.parts), 1)
        self.assertIn("[[1]] Roo wrote this first paragraph.", row.parts[0]["text"])
        self.assertIn("Warm and direct.", row.parts[0]["text"])
        self.assertFalse(row.parts[0]["text"].startswith("!"))

    def test_same_request_id_returns_the_same_row(self):
        self.choose(self.agent)
        with on([self.org.pk]):
            first = self.request()
            self.assertEqual(self.request().pk, first.pk)

    def test_long_articles_are_split_into_parts(self):
        paragraphs = [{"key": f"p{i}", "text": "word " * 120} for i in range(12)]
        parts = reshape.build_parts("ABC", reshape._clean_paragraphs(paragraphs), "")
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part["text"].encode()) < 12000 for part in parts))
        self.assertEqual(sorted(n for part in parts for n in part["numbers"]), list(range(1, 13)))

    def test_marker_text_in_a_paragraph_is_refused(self):
        with self.assertRaises(reshape.Refused):
            reshape._clean_paragraphs([{"key": "p1", "text": "Sneaky [[END X]] text"}])


class WorkerTests(VoiceReshapeTestCase):
    def setUp(self):
        super().setUp()
        self.choose(self.agent)
        self.room = FakeRoom()
        patch = mock.patch("agent_runtime.dot_matrix.configured_binding", return_value=self.room)
        patch.start()
        self.addCleanup(patch.stop)

    def queued(self):
        with on([self.org.pk]):
            return self.request()

    def tick(self):
        with on([self.org.pk]):
            worker.dispatch()
        return ArticleVoiceReshape.objects.get(request_id="req-00001")

    def test_sends_once_then_reads_a_streamed_reply(self):
        row = self.queued()
        self.assertEqual(self.tick().state, "waiting")
        self.assertEqual(self.tick().state, "waiting")  # no reply yet, and no second send
        self.assertEqual(sum(1 for event in self.room.events if event["sender"] == HUMAN), 1)
        marker = row.parts[0]["marker"]
        first = self.room.say("[[1]] I wrote this")
        self.assertEqual(self.tick().state, "waiting")  # still streaming, no end marker
        self.room.edit(first, f"[[1]] I wrote this first bit.\n\n[[2]] And this one.\n[[END {marker}]]")
        row = self.tick()
        self.assertEqual(row.state, "answered")
        self.assertEqual(row.replies, {"sections.a.paragraphs[0]": "I wrote this first bit.",
                                       "sections.a.paragraphs[1]": "And this one."})

    def test_reply_split_over_two_messages(self):
        row = self.queued()
        self.tick()
        self.room.say("[[1]] One.")
        self.room.say(f"[[2]] Two.\n[[END {row.parts[0]['marker']}]]")
        self.assertEqual(self.tick().replies["sections.a.paragraphs[1]"], "Two.")

    def test_unknown_markers_and_chatter_are_dropped(self):
        row = self.queued()
        self.tick()
        self.room.say(f"Sure! [[1]] One. [[9]] Extra. [[END {row.parts[0]['marker']}]]")
        row = self.tick()
        self.assertEqual(row.replies, {"sections.a.paragraphs[0]": "One."})

    def test_reply_without_markers_fails(self):
        row = self.queued()
        self.tick()
        self.room.say(f"Which tone would you like? [[END {row.parts[0]['marker']}]]")
        self.assertEqual((self.tick().state, self.tick().reason), ("failed", "reply_without_markers"))

    def test_approval_poll_ends_the_request_and_is_never_answered(self):
        self.queued()
        self.tick()
        self.room.add(DOT, {"org.matrix.msc3381.poll.start": {}}, kind=dot_matrix.POLL_START)
        row = self.tick()
        self.assertEqual((row.state, row.reason), ("failed", "agent_asked_for_approval"))
        self.assertFalse(any(event["type"] == dot_matrix.POLL_RESPONSE for event in self.room.events))

    def test_task_needing_input_ends_the_request(self):
        self.queued()
        self.tick()
        self.room.add(DOT, {"msgtype": "m.notice", "body": "Working",
                            "au.mlai.dot.presentation": {"version": 1, "kind": "task", "title": "x", "status": "needsInput"}})
        self.assertEqual(self.tick().reason, "agent_task_needsInput")

    def test_sign_out_mid_wait_ends_the_request(self):
        self.queued()
        self.tick()
        with mock.patch("agent_runtime.bridge_signin.connection", return_value="reconnect_required"):
            row = self.tick()
        self.assertEqual((row.state, row.reason), ("failed", "agent_signed_out"))

    def test_bridge_outage_retries_until_the_deadline(self):
        self.queued()
        with mock.patch.object(FakeRoom, "verify_room", side_effect=dot_matrix.BridgeUnavailable()):
            self.assertEqual(self.tick().state, "queued")
        ArticleVoiceReshape.objects.update(deadline_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.tick().state, "timed_out")

    def test_retried_send_reuses_the_transaction_id(self):
        row = self.queued()
        sent = []
        with mock.patch("agent_runtime.dot_matrix.send_text", side_effect=lambda b, text, txn: sent.append(txn) or {"event_id": "$x"}):
            self.tick()
        self.assertEqual(sent, [worker.transaction_id(row, 0)])

    def test_switch_off_stops_the_worker(self):
        self.queued()
        worker.dispatch()
        self.assertEqual(ArticleVoiceReshape.objects.get().state, "queued")


class HttpTests(VoiceReshapeTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def post(self, path, data, key=KEY):
        return self.client.post(path, data, format="json", HTTP_X_VOICE_RESHAPE_KEY=key)

    def test_shared_service_key_is_not_enough(self):
        with on([self.org.pk]):
            response = self.client.post("/api/content-factory/runs/run-1/voice-reshape", {}, format="json",
                                        HTTP_X_API_KEY="synthetic-ci-content-key")
        self.assertIn(response.status_code, (401, 403))

    def test_short_configured_key_refuses_everyone(self):
        with on([self.org.pk]), override_settings(CONTENT_FACTORY_VOICE_RESHAPE_KEY="short"):
            response = self.post("/api/content-factory/runs/run-1/voice-reshape", {}, key="short")
        self.assertIn(response.status_code, (401, 403))

    def test_request_status_and_outcome(self):
        self.choose(self.agent)
        body = {"request_id": "req-00001", "voice_brief": "",
                "paragraphs": [{"key": "p1", "text": "Roo's words."}]}
        with on([self.org.pk]):
            created = self.post("/api/content-factory/runs/run-1/voice-reshape", body)
            self.assertEqual(created.status_code, 201)
            self.assertEqual(created.json()["state"], "queued")
            ContentFactoryRun.objects.filter(pk=self.run.pk).update(updated_at=timezone.now() - timedelta(minutes=9))
            status = self.client.get("/api/content-factory/runs/run-1/voice-reshape/req-00001",
                                     HTTP_X_VOICE_RESHAPE_KEY=KEY)
            self.assertEqual(status.json()["final"], False)
            # Waiting on the agent keeps the run from looking stalled.
            self.assertGreater(ContentFactoryRun.objects.get(pk=self.run.pk).updated_at, timezone.now() - timedelta(minutes=1))
            ArticleVoiceReshape.objects.update(state="answered", replies={"p1": "My words."})
            outcome = self.post("/api/content-factory/runs/run-1/voice-reshape/req-00001/outcome", {
                "phase": "final", "adopted": True, "sent": 1, "kept": 1, "reason": "",
                "paragraphs": [{"path": "p1", "roo_text": "Roo's words.", "agent_text": "My words."}]})
            self.assertEqual(outcome.status_code, 200)
            self.client.force_authenticate(self.founder)
            with mock.patch("content_factory.vibe_marketing_views._resolve_context_or_response",
                            return_value=(mock.Mock(organization=self.org), None)):
                founder = self.client.get("/api/v1/vibe-marketing/article-voice-agent/").json()
        self.assertEqual(founder["choice"], {"agentId": str(self.agent.pk)})
        self.assertEqual(founder["agents"][0]["name"], "Maek")
        self.assertEqual(founder["runs"]["run-1"]["state"], "reshaped")
        self.assertEqual(founder["runs"]["run-1"]["paragraphs"][0]["rooText"], "Roo's words.")

    def test_founder_sees_nothing_while_switched_off(self):
        self.client.force_authenticate(self.founder)
        with mock.patch("content_factory.vibe_marketing_views._resolve_context_or_response",
                        return_value=(mock.Mock(organization=self.org), None)):
            payload = self.client.get("/api/v1/vibe-marketing/article-voice-agent/").json()
            refused = self.client.put("/api/v1/vibe-marketing/article-voice-agent/", {"agentId": None}, format="json")
        self.assertEqual((payload["available"], payload["agents"]), (False, []))
        self.assertEqual(refused.status_code, 404)

    def test_founder_choice_needs_consent(self):
        self.client.force_authenticate(self.founder)
        with on([self.org.pk]), mock.patch("content_factory.vibe_marketing_views._resolve_context_or_response",
                                            return_value=(mock.Mock(organization=self.org), None)):
            refused = self.client.put("/api/v1/vibe-marketing/article-voice-agent/",
                                      {"agentId": str(self.agent.pk)}, format="json")
            chosen = self.client.put("/api/v1/vibe-marketing/article-voice-agent/",
                                     {"agentId": str(self.agent.pk), "consent": True}, format="json")
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(chosen.json()["choice"], {"agentId": str(self.agent.pk)})
        event = AgentAuditEvent.objects.filter(event_type=reshape.CHOICE_EVENT).latest("pk")
        self.assertEqual(event.metadata["consent_version"], reshape.CONSENT_VERSION)
        self.assertIn("in your name", event.metadata["consent_text"])


class ChatRouteTests(TestCase):
    def test_founder_view_is_served_to_the_chat_apps(self):
        from django.urls import resolve
        match = resolve("/api/v1/my-startup/vibe-marketing/article-voice-agent/")
        self.assertEqual(match.func.view_class.__name__, "MyStartupArticleVoiceAgentView")
