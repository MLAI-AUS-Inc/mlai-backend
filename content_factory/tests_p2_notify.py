"""Real PostgreSQL ledger/rights tests with all outbound delivery mocked."""
from django.db import connections
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from html import escape
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import cache
from django.db import close_old_connections, connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings, tag
from django.utils import timezone
from django.test.utils import CaptureQueriesContext

from core.models import User
from . import founder_journey as journeys, founder_journey_p2 as projection, founder_transitions as transitions
from . import founder_notification_outbox as drafts, website_notification_transport as transport
REAL_POST_EMAIL = transport.post_email
from .models import ContentFactoryCallbackEvent, OrganizationContentConfig
from .self_heal_testing import ALL_FLAGS_ON, make_p2_org, make_named_legacy_org, make_stamped_run, make_unstamped_run, fake_member_context, fake_provider
from .website_models import WebsiteConnection


FLAGS = {**ALL_FLAGS_ON, "RESEND_API_KEY": "synthetic", "COMMUNITY_CHAT_FRONTEND_URL": "https://chat.mlai.au",
    "ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP": 0, "ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD": 0}


class TopicHandoffNoticeTests(SimpleTestCase):
    def test_current_choices_link_to_the_scoped_selection_form(self):
        from .discovery_handoff import selection_request_id
        run = SimpleNamespace(run_id="run/1", organization_id=3)
        with override_settings(COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test"):
            self.assertEqual(projection.destination(None, "company-3", run_id=run.run_id, ask="choose_research_topic"),
                "https://chat.example.test/my-startup/runs/run%2F1?company_id=company-3&topic_selection=1")
        self.assertEqual(selection_request_id(run.organization_id, run.run_id), selection_request_id(run.organization_id, run.run_id))
        self.assertNotEqual(selection_request_id(run.organization_id, run.run_id), selection_request_id(4, run.run_id))

    def test_latest_manual_unconsumed_selection_is_bound_to_one_workspace_and_source(self):
        from . import discovery_handoff
        from . import vibe_marketing_views as views
        from workflow_runs.models import ContentFactoryRun
        cfg = SimpleNamespace(organization_id=3, organization=SimpleNamespace(domain="example.test"), pillar_strategy={})
        row = SimpleNamespace(run_id="original", organization_id=3, workflow="auto_discovery",
            status="awaiting_confirmation", run_request={}, result={})
        query = self.enterContext(patch.object(ContentFactoryRun.objects, "filter"))
        source = query.return_value.order_by.return_value.first
        source.return_value = row
        child = query.return_value.filter.return_value.exists
        child.return_value = False
        choices = self.enterContext(patch.object(views, "_topic_selection_candidates_for_source",
            return_value=[{"sourceRunId": "other"}, {"sourceRunId": "original", "id": "topic"}]))
        self.assertEqual(discovery_handoff.pending_selection(cfg), (row, [{"sourceRunId": "original", "id": "topic"}]))
        query.assert_any_call(organization_id=3, workflow="auto_discovery")
        query.return_value.order_by.assert_called_with("-created_at", "-pk")
        query.assert_any_call(organization_id=3, workflow__in=("article_generation", "direct_generate", "confirmed_topic"))
        for request in ({"client_request_id": "automation-research:1"},
                        {"request_source": "mlai_backend_scheduler"}, {"notification_context": {"automation": 1}}):
            row.run_request = request
            self.assertIsNone(discovery_handoff.pending_selection(cfg))
        row.run_request = {}
        child.return_value = True
        self.assertIsNone(discovery_handoff.pending_selection(cfg))
        child.return_value = False
        choices.return_value = []
        self.assertIsNone(discovery_handoff.pending_selection(cfg))
        choices.reset_mock()
        source.return_value = SimpleNamespace(status="completed")
        self.assertIsNone(discovery_handoff.pending_selection(cfg))
        choices.assert_not_called()

    def test_authoritative_source_exposes_only_the_current_verified_choices(self):
        from . import vibe_marketing_views as views
        from workflow_runs.models import ContentFactoryRun
        organization = SimpleNamespace(pk=3, domain="example.test")
        config = SimpleNamespace(pillar_strategy={})
        row = SimpleNamespace(run_id="source", workflow="auto_discovery", status="awaiting_confirmation",
            run_request={}, result={"options": [{"keyword": "borrowed snapshot", "volume": 500}]})
        query = self.enterContext(patch.object(ContentFactoryRun.objects, "filter"))
        query.return_value.first.return_value = row
        self.enterContext(patch("content_factory.run_reconciliation.authoritative_run", return_value=True))
        principal = self.enterContext(patch("content_factory.run_execution_control.require_current_principal"))
        proof = self.enterContext(patch("content_factory.run_topic_delivery.verified_topic_delivery", return_value=None))
        self.enterContext(patch.object(views, "list_topic_feedback", return_value=[]))
        self.enterContext(patch.object(views, "_enrich_topic_candidates", side_effect=lambda org, options, **kwargs: options))
        self.assertEqual(views._topic_selection_candidates_for_source(organization, config, row.run_id), [])
        proof.return_value = {"payload": {"selection": {"options": [{"keyword": "verified choice", "volume": 500}]}}}
        actual = views._topic_selection_candidates_for_source(organization, config, row.run_id)
        self.assertEqual([(c["keyword"], c["sourceRunId"]) for c in actual], [("verified choice", "source")])
        proof.assert_called_with(row, current=True)
        principal.side_effect = ValueError("revoked")
        self.assertEqual(views._topic_selection_candidates_for_source(organization, config, row.run_id), [])

    def test_guided_article_replay_returns_original_child_without_starting_or_charging_again(self):
        from . import discovery_handoff, vibe_marketing_views as views
        from core.actor_ids import actor_ids_for_user
        from workflow_runs.models import ContentFactoryRun
        user = SimpleNamespace(pk=5, is_active=True)
        context = SimpleNamespace(organization=SimpleNamespace(pk=3))
        cfg = SimpleNamespace(organization_id=3)
        key = discovery_handoff.selection_request_id(3, "source")
        data = {"sourceRunId": "source", "topicCandidateId": "choice", "clientRequestId": key}
        self.enterContext(patch.object(views, "_get_config", return_value=cfg))
        self.enterContext(patch.object(discovery_handoff, "pending_selection", return_value=None))
        charge = self.enterContext(patch.object(views, "_charge_roo_points_for_article"))
        dispatch = self.enterContext(patch.object(views, "_queue_content_factory_run"))
        query = self.enterContext(patch.object(ContentFactoryRun.objects, "filter"))
        accepted = query.return_value.only.return_value.first
        accepted.return_value = SimpleNamespace(run_id="paid-child", status="queued")
        replay = views.start_article_generation(user=user, context=context, data=data)
        self.assertEqual((replay.status_code, replay.data["runId"]), (202, "paid-child"))
        query.assert_called_once_with(organization_id=3, workflow__in=("article_generation", "direct_generate"),
            run_request__source_run_id="source", run_request__client_request_id=key,
            run_request__topic_candidate_id="choice", slack_user_id__in=actor_ids_for_user(user))
        accepted.return_value = None
        response = views.start_article_generation(user=user, context=context, data=data)
        self.assertEqual(response.status_code, 409)
        charge.assert_not_called()
        dispatch.assert_not_called()

    def test_72h_clock_reserves_one_latest_reminder_with_same_source(self):
        from .models import OrganizationContentConfig
        now = timezone.now()
        item = "research:source"
        config = SimpleNamespace(pk=1, pillar_strategy={})
        state = {"ask": "choose_research_topic", "state": "your_turn", "run_id": "source"}
        previous = {"at": now.isoformat()}
        reserve = self.enterContext(patch.object(transitions, "_reserve", return_value=1))
        self.enterContext(patch.object(OrganizationContentConfig.objects, "filter"))
        key = self.enterContext(patch.object(transitions, "_reminder_queued", return_value=False))
        for hours, count in [(23, 0), (72, 1)]:
            self.assertEqual(transitions._remind(config, item, state, previous,
                now=now + timedelta(hours=hours), budget=None), count)
        reserve.assert_called_once_with(config, item, "your_turn_reminder_72h", state, now=now + timedelta(hours=72))
        key.return_value = True
        self.assertEqual(transitions._remind(config, item, state, previous,
            now=now + timedelta(hours=74), budget=None), 0)
        reserve.assert_called_once()

    @override_settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True, MY_STARTUP_TURN_REMINDERS_ENABLED=True)
    def test_revoked_consent_or_superseded_selection_never_reaches_email_transport(self):
        from . import discovery_handoff
        from .models import NotificationChannel
        org = SimpleNamespace(pk=4)
        cfg = SimpleNamespace(organization=org, organization_id=4)
        user = SimpleNamespace(pk=7, email="founder@example.test", email_verified_at=timezone.now())
        run = SimpleNamespace(run_id="source", slack_user_id="mlai_user:7", run_request={}, result={})
        notice = {"key": "notice", "item": "research:source", "event": "your_turn_reminder_72h",
                  "run_id": "source", "user_id": 7, "ask": "choose_research_topic", "channel": "email"}
        self.enterContext(patch.object(transitions, "_assert_claim"))
        recipients = self.enterContext(patch.object(transitions, "resolve_recipients", return_value=[user]))
        lookup = self.enterContext(patch.object(discovery_handoff, "pending_discovery", return_value=run))
        routes = self.enterContext(patch.object(NotificationChannel.objects, "filter"))
        routes.return_value.exists.return_value = False
        send = self.enterContext(patch.object(transport, "post_email"))
        self.assertEqual(transitions._deliver(SimpleNamespace(), cfg, notice, now=timezone.now()), "skipped")
        routes.assert_called_with(organization_id=4, user=user, channel_type="email", route_id__iexact=user.email,
                                  consent_state="active", delivery_enabled=True, verified_at__isnull=False)
        routes.return_value.exists.return_value = True
        with patch("system_email.api._suppressed", return_value=True):
            self.assertIsNone(transitions._current(cfg, notice, now=timezone.now()))
        with patch("system_email.api._suppressed", return_value=False):
            self.assertIs(transitions._current(cfg, notice, now=timezone.now()), user)
            # The MLAI Chat DM reaches the requester without an email route.
            self.assertIs(transitions._current(cfg, {**notice, "channel": "dm"}, now=timezone.now()), user)
            run.slack_user_id = "mlai_user:8"
            self.assertIsNone(transitions._current(cfg, notice, now=timezone.now()))
            self.assertIsNone(transitions._current(cfg, {**notice, "channel": "dm"}, now=timezone.now()))
        lookup.return_value = None
        self.assertIsNone(transitions._current(cfg, notice, now=timezone.now()))
        recipients.return_value = []
        lookup.reset_mock()
        self.assertIsNone(transitions._current(cfg, notice, now=timezone.now()))
        lookup.assert_not_called()
        send.assert_not_called()


class TransitionEmailRenderingTests(SimpleTestCase):
    def setUp(self):
        self.row = SimpleNamespace()
        self.config = SimpleNamespace()
        self.user = SimpleNamespace(email="owner@example.test")
        self.link = "https://chat.mlai.au/my-startup/runs/run-1/draft?company_id=example&tab=review"
        self.notice = {
            "channel": "email", "key": "founder-transition:example",
            "subject": "Please check your draft", "body": "Your draft is ready.",
            "button": "Read your article", "link": self.link,
        }
        self.enterContext(patch.object(transitions, "_assert_claim"))
        self.enterContext(patch.object(transitions, "_current", return_value=self.user))
        self.enterContext(patch.object(projection, "verified_email", return_value=True))
        self.checkpoint = self.enterContext(patch.object(transitions, "_checkpoint"))
        self.post_email = self.enterContext(patch.object(transport, "post_email"))

    def test_new_email_checkpoints_brand_layout_and_original_deep_link(self):
        self.assertEqual(transitions._deliver(self.row, self.config, self.notice, now=timezone.now()), "sent")

        payload = self.notice["payload"]
        self.assertEqual(payload["text"], f"Your draft is ready.\n\nRead your article: {self.link}")
        self.assertIn("Read your article", payload["html"])
        self.assertIn(f'href="{escape(self.link)}"', payload["html"])
        self.checkpoint.assert_called_once_with(self.config, self.row, self.notice)
        self.post_email.assert_called_once_with(payload, self.notice["key"], exact_key=True)

    def test_retry_sends_preexisting_plain_payload_under_the_same_key(self):
        payload = {
            "from": "MLAI <notifications@example.test>", "to": [self.user.email],
            "subject": self.notice["subject"], "text": f"Your draft is ready.\n\nRead your article: {self.link}",
        }
        self.notice["payload"] = payload
        expected = deepcopy(payload)
        with patch.object(transitions, "render_transactional_email") as render:
            self.assertEqual(transitions._deliver(self.row, self.config, self.notice, now=timezone.now()), "sent")
        render.assert_not_called()
        self.checkpoint.assert_not_called()
        self.post_email.assert_called_once_with(expected, self.notice["key"], exact_key=True)

    def _topics(self):
        return [{"rank": index + 1, "title": f"Topic {index + 1}", "keyword": f"keyword {index + 1}",
                 "pick_url": self.link + f"&topic=topic%3A{index}", "volume_label": "1.2k searches a month",
                 "trend_status": "rising", "trend_percent": 42.0, "trend_period": "Jun 2026 – Nov 2026",
                 "trend_source": "Google searches", "history": [10, 20, 30, 40, 50, 60],
                 "history_labels": ["Jun", "Jul", "Aug", "Sep", "Oct", "Nov"], "difficulty": 22,
                 "why": "<Few> good answers exist.", "chart_url": ""} for index in range(3)]

    def test_topic_notice_email_lists_three_topics_with_trends_and_pick_links(self):
        self.notice.update(subject="Your article topics are ready", topics=self._topics())
        self.assertEqual(transitions._deliver(self.row, self.config, self.notice, now=timezone.now()), "sent")
        payload = self.notice["payload"]
        self.assertEqual(payload["subject"], "Pick your next article")
        self.assertEqual(payload["html"].count("Write this one"), 3)
        for index in range(3):
            self.assertIn(escape(self.link + f"&topic=topic%3A{index}"), payload["html"])
            self.assertIn(f"Pick {index + 1}: {self.link}&topic=topic%3A{index}", payload["text"])
        self.assertIn("Rising ↑ +42%", payload["html"])
        self.assertIn("1.2k searches a month", payload["text"])
        self.assertIn("Easy to rank (22/100)", payload["html"])
        self.assertIn("&lt;Few&gt; good answers exist.", payload["html"])
        self.assertIn("▁▂▄▅▇█ Rising", payload["text"])
        self.assertIn("We only start writing once you pick a topic.", payload["text"])

    def test_topic_notice_chat_message_lists_topics_as_markdown(self):
        self.notice.update(channel="dm", topics=self._topics())
        text = transitions._chat_text(self.notice)
        self.assertTrue(text.startswith("**Pick your next article.**"))
        self.assertEqual(text.count("[Write this one]("), 3)
        self.assertIn("**1. Topic 1**", text)
        self.assertIn(f"[See all your topics]({self.link})", text)

    def test_setup_run_awaiting_the_founder_is_never_called_a_draft(self):
        org = SimpleNamespace(pk=194)
        config = SimpleNamespace(website_connection=None)
        with patch.object(projection, "run_decision", return_value=None):
            for workflow, expected in (("article_system_setup", "approve_setup"),
                                       ("hosted_native_verification", "approve_setup"),
                                       ("article_generation", "review_draft")):
                run = SimpleNamespace(run_id="run", workflow=workflow, status="approval_required", approval_state="pending",
                                      result={}, run_request={"self_heal_policy_v1": {"cohort": "p2"}})
                self.assertEqual(transitions.item_state(org, run, config=config, now=timezone.now())["ask"], expected)

    def test_draft_notice_shows_the_article_screenshot(self):
        shot = "https://firebasestorage.googleapis.com/v0/b/x/o/shot.png?alt=media&token=t"
        self.notice["screenshot"] = shot
        self.assertEqual(transitions._deliver(self.row, self.config, self.notice, now=timezone.now()), "sent")
        self.assertIn(f'src="{escape(shot)}"', self.notice["payload"]["html"])
        self.assertIn("Read your article", self.notice["payload"]["html"])
        self.assertIn(f"![Screenshot of your article]({shot})", transitions._chat_text(self.notice))


@override_settings(**FLAGS)
class NotificationTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        cache.clear()
        self.fixture = make_p2_org()
        self.org, self.owner, self.company = self.fixture.organization, self.fixture.owner, self.fixture.company
        self.owner.email_verified_at = timezone.now()
        self.owner.first_name = "Pat"
        self.owner.save(update_fields=["email_verified_at", "first_name"])
        self.now = timezone.now()
        self.sent = []
        self.enterContext(patch.object(transport, "post_email", side_effect=self.send))
        self.enterContext(patch.object(drafts, "_devices", return_value=[]))
        self.enterContext(patch.object(journeys, "terms_out_of_date", return_value=False))
        self.enterContext(patch.object(journeys, "_website_journey_facts", return_value={}))
        self.enterContext(patch.object(journeys, "article_price_and_balance", return_value=(12, 20)))

    def send(self, payload, key, **kwargs):
        self.assertFalse(connection.in_atomic_block)
        self.assertTrue(kwargs.get("exact_key"))
        self.assertLessEqual(len(key), 256)
        self.sent.append((deepcopy(payload), key))
        return "synthetic-message"

    def make_run(self, result=None, *, status="blocked", workflow="article_generation"):
        return make_stamped_run(self.org, status=status, workflow=workflow, result=result or {}, run_request={"delivery_mode": "review_draft"})

    def reserve(self, run, *, event=None, ask="review_draft", item=None):
        from organizations.models import Organization
        with transaction.atomic():
            Organization.objects.select_for_update().get(pk=self.org.pk)
            config = OrganizationContentConfig.objects.select_for_update().get(pk=self.fixture.config.pk)
            config.organization = self.org
            state = {"state": "your_turn", "ask": ask, "run_id": run.run_id, "run": run}
            if event:return transitions._reserve(config, item or "article:" + run.run_id, event, state, now=self.now)
            return transitions.observe(config, item or "article:" + run.run_id, state, now=self.now)

    def ready(self):
        return self.make_run({"draft_ready_v1": {"version": 1, "at": self.now.isoformat(), "revision": "review-1"}}, status="running")

    def test_two_members_get_individual_keys_and_no_cross_recipient_email(self):
        a = User.objects.create_user(email="member-a@synthetic.example", email_verified_at=self.now)
        b = User.objects.create_user(email="member-b@synthetic.example", email_verified_at=self.now)
        run = self.ready()
        with fake_member_context(members=(a.pk, b.pk), owner_ids=(self.owner.pk,)):
            self.assertEqual(self.reserve(run), 6)
            self.assertEqual(self.reserve(run), 0)
            self.assertEqual(transitions.drain(self.now)["sent"], 3)
            self.assertEqual(transitions.drain(self.now)["sent"], 0)
        self.assertEqual(len({key for _, key in self.sent}), 3)
        self.assertEqual({p["to"][0] for p, _ in self.sent}, {self.owner.email, a.email, b.email})
        for payload, key in self.sent:
            self.assertEqual(len(payload["to"]), 1)
            self.assertNotIn("cc", payload)
            self.assertNotIn("bcc", payload)
            for email in {self.owner.email, a.email, b.email} - set(payload["to"]):
                self.assertNotIn(email, json.dumps(payload))

    def test_removed_member_is_dropped_at_send_time_and_owner_ask_is_owner_only(self):
        member = User.objects.create_user(email="removed@synthetic.example", email_verified_at=self.now)
        run = self.ready()
        with fake_member_context(members=(member.pk,), owner_ids=(self.owner.pk,)):
            self.reserve(run)
        with fake_member_context(owner_ids=(self.owner.pk,)):
            transitions.drain(self.now)
        self.assertEqual([payload["to"] for payload, _ in self.sent], [[self.owner.email]])
        self.sent.clear()
        with fake_member_context(members=(member.pk,), owner_ids=(self.owner.pk,)):
            self.assertEqual(self.reserve(run, ask="approve_setup", item="website:" + str(self.org.pk)), 2)

    def test_unverified_email_is_skipped_and_p1_requester_does_not_fall_back_after_removal(self):
        run = self.ready()
        self.reserve(run)
        self.owner.email_verified_at = None
        self.owner.save(update_fields=["email_verified_at"])
        transitions.drain(self.now)
        self.assertEqual(self.sent, [])
        member = User.objects.create_user(email="former@synthetic.example", email_verified_at=self.now)
        run.run_request["roo_points_requested_by_user_id"] = member.pk
        self.assertEqual(drafts.recipient(run, self.org), (None, None))

    def test_reminders_are_once_at_24_and_72_hours_and_reproject_before_send(self):
        run = self.ready()
        self.reserve(run)
        transitions.drain(self.now)
        self.fixture.config.refresh_from_db()
        with transaction.atomic():
            config = OrganizationContentConfig.objects.select_for_update().get(pk=self.fixture.config.pk)
            config.organization = self.org
            state = {"state": "your_turn", "ask": "review_draft", "run_id": run.run_id, "run": run}
            self.assertEqual(transitions.observe(config, "article:" + run.run_id, state, now=self.now + timedelta(hours=24)), 2)
            self.assertEqual(transitions.observe(config, "article:" + run.run_id, state, now=self.now + timedelta(hours=72)), 2)
            self.assertEqual(transitions.observe(config, "article:" + run.run_id, state, now=self.now + timedelta(hours=73)), 0)
        run.status = "cancelled"
        run.save(update_fields=["status"])
        for row in ContentFactoryCallbackEvent.objects.filter(event_type=transitions.EVENT_TYPE, processed_at__isnull=True):
            ContentFactoryCallbackEvent.objects.filter(pk=row.pk).update(created_at=row.emitted_at)
        transitions.drain(self.now + timedelta(hours=73))
        self.assertEqual(len(self.sent), 1)

    def observe_at(self, run, at, *, budget=None, ask="review_draft"):
        with transaction.atomic():
            config = OrganizationContentConfig.objects.select_for_update().get(pk=self.fixture.config.pk)
            config.organization = self.org
            state = {"state": "your_turn", "ask": ask, "run_id": run.run_id, "run": run}
            return transitions.observe(config, "article:" + run.run_id, state, now=at, budget=budget)

    def old_ready(self, days=10):
        from workflow_runs.models import ContentFactoryRun
        run = self.ready()
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=self.now - timedelta(days=days))
        run.refresh_from_db()
        return run

    def queued_items(self):
        outbox = transitions.mapping(transitions.mapping(OrganizationContentConfig.objects.get(
            pk=self.fixture.config.pk).pillar_strategy.get("founder_notices")).get("outbox"))
        return outbox.values()

    def test_turning_reminders_on_for_a_cohort_of_old_asks_sends_at_most_the_cap(self):
        runs = [self.old_ready() for _ in range(transitions.FIRST_RUN_SEND_CAP + 3)]
        budget = transitions.first_run_budget()
        for run in runs:
            self.observe_at(run, self.now, budget=budget)
        items = {notice["item"] for notice in self.queued_items()}
        self.assertEqual(len(items), transitions.FIRST_RUN_SEND_CAP)
        self.assertEqual(budget["deferred"], 3)
        # The next sweep's allowance picks up the rest; nothing is sent twice.
        later = transitions.first_run_budget()
        for run in runs:
            self.observe_at(run, self.now + timedelta(minutes=5), budget=later)
        self.assertEqual(len({notice["item"] for notice in self.queued_items()}), len(runs))
        self.assertEqual(len(self.queued_items()), 2 * len(runs))

    def test_a_backlog_ask_gets_one_follow_up_only(self):
        run = self.old_ready()
        self.assertEqual(self.observe_at(run, self.now, budget=transitions.first_run_budget()), 2)
        self.assertEqual(self.observe_at(run, self.now + timedelta(hours=24)), 2)
        self.assertEqual(self.observe_at(run, self.now + timedelta(hours=72)), 0)
        self.assertEqual(sorted(notice["event"] for notice in self.queued_items()),
            ["your_turn", "your_turn", "your_turn_reminder_24h", "your_turn_reminder_24h"])

    def test_reminders_switched_on_late_send_one_catch_up_within_the_cap(self):
        fresh = [self.ready() for _ in range(transitions.FIRST_RUN_SEND_CAP + 2)]
        with self.settings(MY_STARTUP_TURN_REMINDERS_ENABLED=False):
            for run in fresh:
                self.observe_at(run, self.now)
        budget = transitions.first_run_budget()
        late = self.now + timedelta(hours=100)
        for run in fresh:
            self.observe_at(run, late, budget=budget)
        reminders = [notice for notice in self.queued_items() if notice["event"].startswith("your_turn_reminder")]
        # The 24 h rung was overtaken: only the 72 h rung, once per ask, within the cap.
        self.assertEqual({notice["event"] for notice in reminders}, {"your_turn_reminder_72h"})
        self.assertEqual(len({notice["item"] for notice in reminders}), transitions.FIRST_RUN_SEND_CAP)
        self.assertEqual(budget["deferred"], 2)
        for run in fresh:
            self.observe_at(run, late + timedelta(hours=200), budget=transitions.first_run_budget())
        reminders = [notice for notice in self.queued_items() if notice["event"].startswith("your_turn_reminder")]
        self.assertEqual(len({notice["item"] for notice in reminders}), len(fresh))
        self.assertEqual(len(reminders), 2 * len(fresh))

    def test_a_new_ask_on_the_same_item_gets_its_own_reminder(self):
        run = self.ready()
        self.observe_at(run, self.now)
        self.assertEqual(self.observe_at(run, self.now + timedelta(hours=24)), 2)
        later = self.now + timedelta(hours=30)
        self.observe_at(run, later, ask="approve_on_github")
        self.assertEqual(self.observe_at(run, later + timedelta(hours=24), ask="approve_on_github"), 2)
        reminders = [(notice["event"], notice["ask"]) for notice in self.queued_items()
                     if notice["event"].startswith("your_turn_reminder")]
        self.assertIn(("your_turn_reminder_24h", "approve_on_github"), reminders)

    def test_first_notices_of_old_live_articles_spend_the_cap(self):
        from workflow_runs.models import ContentFactoryRun
        runs = []
        for _ in range(transitions.FIRST_RUN_SEND_CAP + 2):
            run = self.make_run({"deploy_v1": {"url": "https://synthetic.example/post"}}, status="completed")
            ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=self.now - timedelta(days=30))
            run.refresh_from_db()
            runs.append(run)
        budget = transitions.first_run_budget()
        for run in runs:
            with transaction.atomic():
                config = OrganizationContentConfig.objects.select_for_update().get(pk=self.fixture.config.pk)
                config.organization = self.org
                transitions.observe(config, "article:" + run.run_id, {"state": "done", "ask": None,
                    "run_id": run.run_id, "run": run}, now=self.now, budget=budget)
        self.assertEqual(budget["deferred"], 2)
        self.assertLessEqual(len({notice["item"] for notice in self.queued_items()}), transitions.FIRST_RUN_SEND_CAP)

    def test_lost_provider_ack_retries_exact_frozen_payload_and_key(self):
        run = self.ready()
        self.reserve(run)
        attempts = []
        def lost(payload, key, **kwargs):
            attempts.append((deepcopy(payload), key))
            if len(attempts) == 1:raise transport.NotificationTransportError("email_response_unavailable")
        with patch.object(transport, "post_email", side_effect=lost):
            self.assertEqual(transitions.drain(self.now)["retry"], 1)
            self.assertEqual(transitions.drain(self.now + timedelta(minutes=3))["sent"], 1)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(ContentFactoryCallbackEvent.objects.filter(event_type=transitions.EVENT_TYPE, processed_at__isnull=True).count(), 0)

    def test_lost_dm_ack_replays_the_same_saved_signed_event_and_rechecks_devices(self):
        from agent_runtime import native_crypto
        from uuid import uuid4
        run = self.ready()
        self.reserve(run)
        key = native_crypto.signing_key("01" * 32)
        device = native_crypto.public_key(native_crypto.signing_key("02" * 32))
        events = []
        def post(event):
            self.assertFalse(connection.in_atomic_block)
            events.append(deepcopy(event))
            if len(events) == 1:raise transport.NotificationTransportError("chat_response_unavailable")
        with patch.object(drafts, "_devices", return_value=[device]), patch.object(transport, "notifier_key", return_value=key), patch.object(transport, "open_dm", return_value=str(uuid4())), patch.object(transport, "post_event", side_effect=post):
            self.assertEqual(transitions.drain(self.now)["retry"], 1)
            self.assertEqual(transitions.drain(self.now + timedelta(minutes=3))["sent"], 1)
        self.assertEqual(events[0], events[1])

    def test_dm_claim_lost_during_open_prevents_publish_and_keeps_notice_recoverable(self):
        from agent_runtime import native_crypto
        from uuid import uuid4
        self.reserve(self.ready())
        key = native_crypto.signing_key("01" * 32)
        device = native_crypto.public_key(native_crypto.signing_key("02" * 32))
        def open_dm(*args):
            ContentFactoryCallbackEvent.objects.filter(event_type=transitions.EVENT_TYPE, event_id__endswith=":dm").update(claimed_at=self.now + timedelta(seconds=1))
            return str(uuid4())
        with patch.object(drafts, "_devices", return_value=[device]), patch.object(transport, "notifier_key", return_value=key), patch.object(transport, "open_dm", side_effect=open_dm), patch.object(transport, "post_event") as post:
            self.assertEqual(transitions.drain(self.now)["retry"], 1)
            post.assert_not_called()
        self.assertEqual(ContentFactoryCallbackEvent.objects.filter(event_type=transitions.EVENT_TYPE, processed_at__isnull=True).count(), 1)

    def test_exact_provider_key_bounded_representations_and_frozen_email_change(self):
        full = transitions.logical_key(10**19, "article:" + "r" * 100, "your_turn_reminder_72h", "approve_on_github", 10**19, "email")
        self.assertGreater(len(full), 100)
        self.assertEqual(transitions.bounded_key(full, 100), transitions.bounded_key(full, 100))
        self.assertLessEqual(len(transitions.bounded_key(full + "x" * 200, 256)), 256)
        run = self.ready()
        self.reserve(run)
        with patch.object(transport, "post_email", side_effect=transport.NotificationTransportError("email_response_unavailable")):
            transitions.drain(self.now)
        User.objects.filter(pk=self.owner.pk).update(email="changed@synthetic.example")
        transitions.drain(self.now + timedelta(minutes=3))
        self.assertEqual(self.sent, [])

    def test_journey_precedence_rules_a_to_j_and_completed_channel_evidence(self):
        cases = [
            # B10: an unregistered terminal code is never a generic stop; it reads "fixing".
            ({"error_code": "UNREGISTERED_EXAMPLE"}, "failed", "fixing"),
            ({"strict_pass_v1": {"claims": 1}}, "running", "ask_check_highlighted"),
            ({"draft_ready_v1": {"version": 1, "at": self.now.isoformat(), "revision": "r1"}}, "running", "ask_review_draft"),
            ({"error_code": "SITE_TEST_CHANGE_REQUIRED"}, "blocked", "ask_approve_on_github_site_test"),
            ({"error_code": "BRANCH_PROTECTION_APPROVAL_REQUIRED"}, "blocked", "ask_approve_on_github_protected"),
            ({"error_code": "DEPLOYMENT_NOT_DETECTED"}, "completed", "working_website_update"),
            ({"publish_pr_v1": {"kind": "article"}}, "completed", "working_publishing"),
            ({"error_code": "SYNC_FAILED", "self_heal_v1": {"capped": True}, "points_v1": {"state": "refunded", "points": 12}}, "failed", "stopped"),
            # B23: VALIDATION_ERROR is the founder's add-seed-topics ask now, refunded or not.
            ({"error_code": "VALIDATION_ERROR", "self_heal_v1": {"capped": True}, "points_v1": {"state": "refunded", "points": 12}}, "failed", "ask_add_seed_topics"),
        ]
        for result, status, copy_id in cases:
            run = self.make_run(result, status=status)
            decision = projection.run_decision(self.org, run, config=self.fixture.config, user=self.owner, now=self.now)
            self.assertEqual(decision["copyId"], copy_id, result)
        # A run that Clear saved setup (reset) stopped is not ours to fix: no P2 line.
        run = self.make_run({"cancellation_reason": "system_stop", "cancelled_by": "system",
                             "cancellation_transition": "reset"}, status="cancelled")
        self.assertIsNone(projection.run_decision(self.org, run, config=self.fixture.config, user=self.owner, now=self.now))
        run = self.make_run(status="queued")
        decision = projection.run_decision(self.org, run, config=self.fixture.config, user=self.owner, now=self.now, queue={"queuePosition": 2, "etaSeconds": 180})
        self.assertEqual(decision["copyId"], "working_queue")
        self.assertIn("2nd", decision["body"])
        run = self.make_run({"channel_v1": {"version": 1, "channel": "copy_ready", "waiting_to_publish": True, "dispatch_state": "accepted"}}, status="completed")
        self.assertIsNone(projection.run_decision(self.org, run, config=self.fixture.config, user=self.owner, now=self.now))
        run.result.update(channel_switch_cf_v1={"version": 1, "run_id": run.run_id, "key": run.run_id + ":copy-ready", "delivery_mode": "content_only", "state": "completed"}, content_package={"article_markdown": "Exact saved body"})
        self.assertEqual(projection.run_decision(self.org, run, config=self.fixture.config, user=self.owner, now=self.now)["copyId"], "done_copy_ready_strategy")

    def test_revocation_live_deploy_claims_and_developer_note_are_safe(self):
        from .website_failure_contract import load_registry
        revoked = next(code for code, value in load_registry()["by_code_v2"].items() if value.get("founder_copy_id") == "ask_authorize_github_revoked")
        run = self.make_run({"error_code": revoked})
        self.assertEqual(projection.run_decision(self.org, run, config=self.fixture.config, user=self.owner, now=self.now)["copyId"], "ask_authorize_github_revoked")
        run.result = {"deploy_v1": {"live_at": self.now.isoformat(), "url": "https://public.example/blog/article", "provider": "vercel"}}
        self.assertEqual(projection.run_decision(self.org, run, config=self.fixture.config, user=self.owner, now=self.now)["state"], "done")
        run.result = {"failing_check": "https://internal.example/token=secret", "failure_fingerprint": "member@example.test", "pr_url": "https://github.com/org/repo/pull/1?token=secret"}
        note = projection.developer_note(self.org, run)
        self.assertNotIn("secret", json.dumps(note))
        self.assertNotIn("@", json.dumps(note))
        self.assertIsNone(projection.claims_count(run))

    def test_team_pending_owner_member_fields_connected_by_and_staff_legacy_exception(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        website = WebsiteConnection.objects.create(organization=self.org, repository_id=42, github_repo="fixture/site", installation_id="99", authorized_by=self.owner)
        self.fixture.config.website_connection = website
        self.fixture.config.save(update_fields=["website_connection"])
        with fake_provider("founder_tools.startup_team", viewer_role=lambda user, org: "owner", pending_request_count=lambda org: 2):
            body = journeys.project_founder_journey(self.org, user=self.owner, company=self.company, now=self.now)
        self.assertEqual(body["copyId"], "ask_approve_join_request")
        self.assertEqual(body["team"], {"pendingRequests": 2})
        self.assertEqual(body["website"]["connectedBy"], {"firstName": "Pat"})
        self.assertIs(body["staffConsole"], True)
        with fake_member_context(members=(self.owner.pk,)):
            body = journeys.project_founder_journey(self.org, user=self.owner, company=self.company, now=self.now)
        self.assertEqual(body["viewerRole"], "member")
        self.assertNotIn("team", body)

    def test_every_startups_sends_are_owned_here(self):
        # Plan E7 (D14, D15): the goal notifier stands down for all of them.
        for name in ("la_vie", "talathrive", "vyavos", "pawshare", "mlai"):
            self.assertTrue(transitions.owns_notifications(make_named_legacy_org(name).organization))

    def test_nobody_is_written_to_about_a_run_from_before_p2(self):
        """P2 did not apply to its startup when it was started, so whatever state it was left in is history."""
        waiting = {"draft_ready_v1": {"version": 1, "at": self.now.isoformat(), "revision": "review-1"}}
        runs = [make_unstamped_run(self.org, status=status, result=result, run_request={"delivery_mode": "review_draft"})
                for status, result in (("running", waiting), ("failed", {"error_code": "SOURCE_CHANGED"}),
                                       ("awaiting_approval", {}), ("completed", {"delivery_mode": "review_draft"}))]
        for run in runs:
            with self.subTest(status=run.status):
                self.assertIsNone(transitions.item_state(self.org, run, config=self.fixture.config, now=self.now))
        self.assertEqual(transitions.run_transition_sweep(now=self.now, limit=500)["queued"], 0)
        self.assertEqual(self.sent, [])
        self.assertFalse(ContentFactoryCallbackEvent.objects.filter(event_type=transitions.EVENT_TYPE).exists())
        # Of a run with the stamp the same state is told.
        self.make_run(waiting, status="running")
        transitions.run_transition_sweep(now=self.now, limit=500)
        self.assertEqual([payload["to"] for payload, _ in self.sent], [[self.owner.email]])

    def test_a_reminder_for_a_run_from_before_p2_is_dropped_before_it_is_sent(self):
        run = self.ready()
        self.reserve(run)
        run.run_request.pop("self_heal_policy_v1")
        run.save(update_fields=["run_request"])
        self.assertEqual(transitions.drain(self.now)["sent"], 0)
        self.assertEqual(self.sent, [])

    def test_flagoff_and_two_actual_claims_cannot_send_twice(self):
        with override_settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=False):
            self.assertEqual(transitions.run_transition_sweep(), {"skipped": "flag_off"})
        run = self.ready()
        self.reserve(run)
        row = ContentFactoryCallbackEvent.objects.filter(event_type=transitions.EVENT_TYPE, event_id__endswith=":email").first()
        ContentFactoryCallbackEvent.objects.filter(pk=row.pk).update(claimed_at=self.now)
        self.assertEqual(transitions.drain(self.now)["sent"], 0)
        self.assertEqual(transitions.drain(self.now + timedelta(minutes=11))["sent"], 1)

    def test_p2_ready_receipt_is_announceable_and_draft_export_can_precede_preview(self):
        from .founder_draft_views import founder_draft_review
        run = self.ready()
        self.assertTrue(drafts._announceable(run, self.now))
        kwargs, founder = founder_draft_review(context=SimpleNamespace(organization=self.org), run=run, user=self.owner)
        self.assertTrue(kwargs["allow_preview_pending"])
        self.assertTrue(founder["copyWhilePreviewPending"])
        run.result["draft_ready_v1"]["at"] = "not-a-time"
        self.assertFalse(drafts._announceable(run, self.now))

    def test_website_without_cf_run_uses_current_revocation_and_verified_target(self):
        from .website_models import WebsiteConnectionTarget
        website = WebsiteConnection.objects.create(organization=self.org, repository_id=42, github_repo="fixture/site", installation_id="99", authorized_by=self.owner, state="revoked")
        self.fixture.config.website_connection = website
        self.fixture.config.save(update_fields=["website_connection"])
        transitions.run_transition_sweep(now=timezone.now(), limit=500)
        self.assertEqual(self.sent[-1][0]["subject"], "MLAI needs access to your website on GitHub")
        website.state = "connected"
        website.save(update_fields=["state"])
        WebsiteConnectionTarget.objects.create(connection=website, generation=website.generation,
            target_key="blog", verified_at=timezone.now())
        transitions.run_transition_sweep(now=timezone.now(), limit=500)
        self.assertEqual(self.sent[-1][0]["subject"], "Your blog page is live")

    def test_actual_transport_uses_exact_key_without_legacy_prefix(self):
        from agent_runtime.webhook_transport import WebhookResponse
        with patch.object(transport, "post_webhook", return_value=WebhookResponse(200, b'{"id":"12345678-1234-1234-1234-123456789012"}')) as post:
            REAL_POST_EMAIL({"to": [self.owner.email]}, "founder-transition:exact", exact_key=True)
        self.assertEqual(post.call_args.args[2]["Idempotency-Key"], "founder-transition:exact")

    def test_staff_batch_matches_single_receipts_due_times_redaction_and_replay(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"error_code": "UNKNOWN_SYNTHETIC_FAILURE", "last_transitions": [{"at": self.now.isoformat(), "from": "queued", "to": "blocked"}]})
        detail = {"email": "private@synthetic.example", "run_id": run.run_id}
        with patch.object(alerts.timezone, "now", return_value=self.now):
            identifier = alerts.queue_founder_journey_alert(organization=self.org, alert_reason="unregistered_failure_code", run=run, details=detail)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        expected = config.pillar_strategy["ops_alerts"][identifier]
        strategy = {key: value for key, value in config.pillar_strategy.items() if key != "ops_alerts"}
        OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy=strategy)
        run.result.pop("ops_alerts")
        run.save(update_fields=["result"])
        before = run.updated_at
        specs = [{"organization": self.org, "alert_reason": "unregistered_failure_code", "run": run, "details": detail}]
        self.assertEqual(alerts.queue_founder_journey_alerts_batch(specs, now=self.now), {"ids": [identifier], "created": 1})
        config.refresh_from_db();run.refresh_from_db()
        self.assertEqual(config.pillar_strategy["ops_alerts"][identifier], expected)
        self.assertEqual(run.result["ops_alerts"]["unregistered_failure_code"], expected)
        self.assertEqual(run.updated_at, before)
        self.assertNotIn("private@", json.dumps(expected))
        self.assertEqual(alerts.queue_founder_journey_alerts_batch(specs, now=self.now + timedelta(days=1))["created"], 0)
        config.refresh_from_db()
        self.assertEqual(config.pillar_strategy["ops_alerts"][identifier], expected)

    def test_staff_batch_adopts_a_settled_orphan_mirror_and_preserves_callback_fields(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"error_code": "UNKNOWN_SYNTHETIC_FAILURE"})
        specs = [{"organization": self.org, "alert_reason": "unregistered_failure_code", "run": run}]
        result = alerts.queue_founder_journey_alerts_batch(specs, now=self.now)
        identifier = result["ids"][0]
        settled = {**run.result["ops_alerts"]["unregistered_failure_code"], "state": "sent", "attempts": 1}
        run.result["ops_alerts"]["unregistered_failure_code"] = settled
        run.save(update_fields=["result"])
        config = OrganizationContentConfig.objects.get(organization=self.org)
        config.pillar_strategy.pop("ops_alerts")
        config.save(update_fields=["pillar_strategy"])
        alerts.queue_founder_journey_alerts_batch(specs, now=self.now + timedelta(hours=1))
        config.refresh_from_db()
        self.assertEqual(config.pillar_strategy["ops_alerts"][identifier], settled)

    def test_staff_batch_real_callback_race_cannot_lose_new_status_result_or_clock(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"error_code": "UNKNOWN_SYNTHETIC_FAILURE"})
        ready, done = threading.Event(), threading.Event()
        moved_at = self.now + timedelta(seconds=1)
        def callback():
            close_old_connections()
            try:
                if not ready.wait(5):raise RuntimeError("Batch never reserved config")
                from workflow_runs.models import ContentFactoryRun
                ContentFactoryRun.objects.filter(pk=run.pk).update(status="running", updated_at=moved_at,
                    result={"callback_nonce": "new-cf-state"})
            finally:
                done.set();connections.close_all()
        original = alerts.save_json_rows
        def reserve(rows, field, **kwargs):
            original(rows, field, **kwargs)
            if field == "pillar_strategy":
                ready.set()
                self.assertTrue(done.wait(5))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(callback)
            with patch.object(alerts, "save_json_rows", side_effect=reserve):
                alerts.queue_founder_journey_alerts_batch([{"organization": self.org, "alert_reason": "unregistered_failure_code", "run": run}], now=self.now)
            future.result()
        run.refresh_from_db()
        self.assertEqual((run.status, run.updated_at), ("running", moved_at))
        self.assertEqual(run.result["callback_nonce"], "new-cf-state")
        self.assertIn("unregistered_failure_code", run.result["ops_alerts"])

    def test_many_json_rows_are_saved_as_bulk_update_saves_them_and_nothing_else_moves(self):
        from workflow_runs.models import ContentFactoryRun
        from .json_rows import save_json_rows
        values = [{}, {"said": "it's \"quoted\" \\ {a,b}", "nothing": None, "NULL": "NULL"},
                  {"café 你好 🛶": "a\nb\tc\u2028d"}, {"deep": [{"n": 1}, [], [1.5, -2e-7, 12345678901234567890, True]]},
                  {"long": "x" * 70_000}]
        first, second, other = ([self.make_run({"before": True}) for _ in values] for _ in range(3))
        for old, new, value in zip(first, second, values):
            old.result, new.result = value, value
            new.status = "failed"
        ContentFactoryRun.objects.bulk_update(first, ["result"])
        with CaptureQueriesContext(connection) as queries:
            save_json_rows((run for run in second), "result", batch_size=2)
        if connection.vendor == "postgresql":
            self.assertEqual(len(queries), 3)
        saved = ContentFactoryRun.objects.in_bulk()
        for old, new, value in zip(first, second, values):
            self.assertEqual(saved[old.pk].result, value)
            self.assertEqual((saved[new.pk].result, saved[new.pk].status, saved[new.pk].updated_at),
                             (value, "blocked", new.updated_at))
        self.assertTrue(all(saved[run.pk].result == {"before": True} for run in other))
        with self.assertNumQueries(0):
            save_json_rows([], "result")

    def test_staff_batch_five_hundred_reservations_have_bounded_queries_and_all_receipts(self):
        from organizations.models import Organization
        from workflow_runs.models import ContentFactoryRun
        from . import founder_journey_alerts as alerts
        orgs = Organization.objects.bulk_create([Organization(name="Synthetic alerts", domain=f"alerts-{index}.synthetic.test") for index in range(500)])
        OrganizationContentConfig.objects.bulk_create([OrganizationContentConfig(organization=org) for org in orgs])
        runs = ContentFactoryRun.objects.bulk_create([ContentFactoryRun(organization=org, run_id=f"alerts-{org.pk}", workflow="article_generation", status="blocked") for org in orgs])
        specs = [{"organization": org, "run": run, "alert_reason": "unregistered_failure_code"} for org, run in zip(orgs, runs)]
        with CaptureQueriesContext(connection) as queries:
            result = alerts.queue_founder_journey_alerts_batch(specs, now=self.now)
        self.assertLessEqual(len(queries), 16)
        self.assertEqual((len(result["ids"]), result["created"]), (500, 500))
        self.assertEqual(OrganizationContentConfig.objects.filter(pillar_strategy__has_key="ops_alerts").count(), 500)

    def test_staff_batch_actual_concurrent_replay_reserves_one_unchanged_receipt(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"error_code": "UNKNOWN_SYNTHETIC_FAILURE"})
        specs = [{"organization": self.org, "run": run, "alert_reason": "unregistered_failure_code"}]
        def reserve():
            close_old_connections()
            try:return alerts.queue_founder_journey_alerts_batch(specs, now=self.now)
            finally:connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reserve(), range(2)))
        self.assertEqual(sum(result["created"] for result in results), 1)
        self.assertEqual(results[0]["ids"], results[1]["ids"])
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual(len(config.pillar_strategy["ops_alerts"]), 1)

    @skipUnless(connection.vendor == "postgresql", "Atomic JSON receipt storage uses PostgreSQL")
    def test_single_incident_reservation_has_bounded_database_round_trips(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"provider_state": {"nonce": "keep-current"}})
        before = run.updated_at
        with CaptureQueriesContext(connection) as queries:
            identifier = alerts.queue_founder_journey_alert(
                organization=self.org, alert_reason="our_team_item", run=run)
        self.assertLessEqual(len(queries), 4)
        run.refresh_from_db();self.fixture.config.refresh_from_db()
        self.assertEqual(run.updated_at, before)
        self.assertEqual(run.result["provider_state"], {"nonce": "keep-current"})
        self.assertEqual(run.result["ops_alerts"]["our_team_item"],
                         self.fixture.config.pillar_strategy["ops_alerts"][identifier])

    @skipUnless(connection.vendor == "postgresql", "Atomic JSON receipt storage uses PostgreSQL")
    def test_single_incident_mirror_keeps_an_intervening_callback_and_clock(self):
        from . import founder_journey_alerts as alerts
        from workflow_runs.models import ContentFactoryRun
        run = self.make_run({"old_snapshot": True})
        moved_at = self.now + timedelta(seconds=1)
        original = alerts._postgres_receipt_update
        def reserve(target, *args):
            value = original(target, *args)
            if target == "config":
                self.assertFalse(connection.in_atomic_block)
                ContentFactoryRun.objects.filter(pk=run.pk).update(
                    result={"callback_nonce": "fresh-provider-result"}, status="running", updated_at=moved_at)
            return value
        with patch.object(alerts, "_postgres_receipt_update", side_effect=reserve):
            alerts.queue_founder_journey_alert(organization=self.org, alert_reason="our_team_item", run=run)
        run.refresh_from_db()
        self.assertEqual((run.status, run.updated_at), ("running", moved_at))
        self.assertEqual(run.result["callback_nonce"], "fresh-provider-result")
        self.assertNotIn("old_snapshot", run.result)
        self.assertIn("our_team_item", run.result["ops_alerts"])

    @skipUnless(connection.vendor == "postgresql", "Atomic JSON receipt storage uses PostgreSQL")
    def test_single_incident_replay_keeps_settled_index_and_unrelated_receipts(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"ops_alerts": {"unrelated": {"state": "sent"}}})
        identifier = alerts.queue_founder_journey_alert(organization=self.org, alert_reason="our_team_item", run=run)
        self.fixture.config.refresh_from_db()
        strategy = self.fixture.config.pillar_strategy
        settled = {**strategy["ops_alerts"][identifier], "state": "sent", "attempts": 2}
        strategy["ops_alerts"][identifier] = settled
        strategy["independent_config_nonce"] = "preserved"
        OrganizationContentConfig.objects.filter(pk=self.fixture.config.pk).update(pillar_strategy=strategy)
        self.assertEqual(alerts.queue_founder_journey_alert(
            organization=self.org, alert_reason="our_team_item", run=run, details={"attempts": 99}), identifier)
        run.refresh_from_db();self.fixture.config.refresh_from_db()
        self.assertEqual(run.result["ops_alerts"]["our_team_item"], settled)
        self.assertEqual(run.result["ops_alerts"]["unrelated"], {"state": "sent"})
        self.assertEqual(self.fixture.config.pillar_strategy["independent_config_nonce"], "preserved")

    @skipUnless(connection.vendor == "postgresql", "Atomic JSON receipt storage uses PostgreSQL")
    def test_single_incident_concurrent_queues_reserve_one_receipt(self):
        from . import founder_journey_alerts as alerts
        from workflow_runs.models import ContentFactoryRun
        run = self.make_run({"callback_nonce": "keep"})
        def reserve():
            close_old_connections()
            try:
                current = ContentFactoryRun.objects.get(pk=run.pk)
                return alerts.queue_founder_journey_alert(
                    organization=self.org, alert_reason="our_team_item", run=current)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: reserve(), range(2)))
        self.assertEqual(ids[0], ids[1])
        self.fixture.config.refresh_from_db();run.refresh_from_db()
        self.assertEqual(len(self.fixture.config.pillar_strategy["ops_alerts"]), 1)
        self.assertEqual(run.result["callback_nonce"], "keep")
        self.assertEqual(run.result["ops_alerts"]["our_team_item"],
                         self.fixture.config.pillar_strategy["ops_alerts"][ids[0]])

    @skipUnless(connection.vendor == "postgresql", "Atomic JSON receipt storage uses PostgreSQL")
    def test_single_incident_normalizes_malformed_legacy_containers(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"callback_nonce": "keep", "ops_alerts": ["old-shape"]})
        OrganizationContentConfig.objects.filter(pk=self.fixture.config.pk).update(pillar_strategy=["old-shape"])
        identifier = alerts.queue_founder_journey_alert(organization=self.org, alert_reason="our_team_item", run=run)
        self.fixture.config.refresh_from_db();run.refresh_from_db()
        self.assertEqual(run.result["callback_nonce"], "keep")
        self.assertEqual(run.result["ops_alerts"]["our_team_item"]["alert_id"], identifier)
        self.assertEqual(self.fixture.config.pillar_strategy["ops_alerts"][identifier]["alert_id"], identifier)

    @skipUnless(connection.vendor == "postgresql", "Atomic JSON receipt storage uses PostgreSQL")
    def test_single_incident_still_creates_a_missing_config(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run()
        OrganizationContentConfig.objects.filter(organization=self.org).delete()
        identifier = alerts.queue_founder_journey_alert(organization=self.org, alert_reason="our_team_item", run=run)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual(config.pillar_strategy["ops_alerts"][identifier]["alert_id"], identifier)

    @skipUnless(connection.vendor == "postgresql", "Atomic JSON receipt storage uses PostgreSQL")
    def test_single_incident_reservation_and_mirror_respect_outer_rollback(self):
        from . import founder_journey_alerts as alerts
        run = self.make_run({"callback_nonce": "keep"})
        with self.assertRaisesRegex(RuntimeError, "roll back this reservation"):
            with transaction.atomic():
                alerts.queue_founder_journey_alert(organization=self.org, alert_reason="our_team_item", run=run)
                raise RuntimeError("roll back this reservation")
        self.fixture.config.refresh_from_db();run.refresh_from_db()
        self.assertNotIn("ops_alerts", self.fixture.config.pillar_strategy)
        self.assertEqual(run.result, {"callback_nonce": "keep"})

    def test_reviewed_child_live_projection_keeps_original_article_identity(self):
        source = self.ready()
        digest = "a" * 64
        child = self.make_run({"article_approval_v1": {"source": "publish_reviewed", "approved_body_sha256": digest},
            "publish_reviewed_v1": {"source_run_id": source.run_id, "approved_body_sha256": digest}}, status="running")
        child.run_request.update(source_run_id=source.run_id, approved_body_sha256=digest)
        child.save(update_fields=["run_request"])
        source.result["publish_offer_v1"] = {"run_id": child.run_id}
        decision = projection.run_decision(self.org, source, config=self.fixture.config, user=self.owner, now=self.now)
        self.assertEqual(decision["copyId"], "working_publishing")
        child.result["deploy_v1"] = {"live_at": self.now.isoformat(), "url": "https://" + self.org.domain + "/blog/article"}
        child.save(update_fields=["result"])
        decision = projection.run_decision(self.org, source, config=self.fixture.config, user=self.owner, now=self.now)
        self.assertEqual((decision["headline"], decision["runId"]), ("Your article is live!", source.run_id))
        child.run_request["source_run_id"] = "foreign"
        child.save(update_fields=["run_request"])
        self.assertEqual(projection.run_decision(self.org, source, config=self.fixture.config, user=self.owner, now=self.now)["copyId"], "ask_review_draft")

    def test_actual_concurrent_drains_claim_each_recipient_once(self):
        self.reserve(self.ready())
        def drain():
            close_old_connections()
            try:return transitions.drain(self.now)
            finally:connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: drain(), range(2)))
        self.assertEqual(sum(result["sent"] for result in results), 1)
        self.assertEqual(len(self.sent), 1)

    def test_copy_ready_done_never_sends_article_live_and_real_deploy_does(self):
        run = self.ready()
        with transaction.atomic():
            config = OrganizationContentConfig.objects.select_for_update().get(pk=self.fixture.config.pk)
            config.organization = self.org
            state = {"state": "done", "ask": None, "copyId": "done_copy_ready_strategy", "run": run, "run_id": run.run_id}
            self.assertEqual(transitions.observe(config, "article:" + run.run_id, state, now=self.now), 0)
            run.result["deploy_v1"] = {"url": "https://" + self.org.domain + "/blog/article", "live_at": self.now.isoformat()}
            self.assertEqual(transitions.observe(config, "article:" + run.run_id, state, now=self.now), 2)

    def test_join_seams_send_only_current_member_or_owner_and_reminders_use_request_identity(self):
        member = User.objects.create_user(email="joined@synthetic.example", first_name="Jo", email_verified_at=self.now)
        with fake_member_context(members=(member.pk,), owner_ids=(self.owner.pk,)):
            self.assertEqual(transitions.notify_join_approved(self.org, member_user=member), 2)
            self.assertEqual(transitions.notify_member_joined(self.org, member_user=member), 2)
            transitions.drain(timezone.now())
        self.assertEqual({payload["to"][0] for payload, _ in self.sent}, {member.email, self.owner.email})

    def test_five_hundred_dormant_orgs_add_no_per_org_scan_cost(self):
        from organizations.models import Organization
        orgs = Organization.objects.bulk_create([Organization(name="Synthetic dormant", domain=f"dormant-{index}.synthetic.test") for index in range(500)])
        OrganizationContentConfig.objects.bulk_create([OrganizationContentConfig(organization=org) for org in orgs])
        started = time.monotonic()
        result = transitions.run_transition_sweep(now=self.now, limit=500)
        elapsed = time.monotonic() - started
        self.assertEqual(result["checked"], 0)
        self.assertLess(elapsed, 2.0)
        from .self_heal_sweeps import run_self_heal_sweeps
        started = time.monotonic()
        combined = run_self_heal_sweeps(now=self.now)
        elapsed = time.monotonic() - started
        self.assertNotIn("missing", combined.values())
        self.assertNotIn("error", combined.values())
        self.assertLess(elapsed, 2.0)

    @tag("p2_performance")
    def test_full_tick_at_five_hundred_pending_items_is_bounded(self):
        from organizations.models import Organization
        from workflow_runs.models import ContentFactoryRun
        from .self_heal_sweeps import run_self_heal_sweeps
        additional = Organization.objects.bulk_create([Organization(name="Synthetic pending", domain=f"pending-{index}.synthetic.test") for index in range(499)])
        orgs = [self.org, *additional]
        self.fixture.config.refresh_from_db()
        OrganizationContentConfig.objects.bulk_create([OrganizationContentConfig(organization=org,
            pillar_strategy=deepcopy(self.fixture.config.pillar_strategy)) for org in additional])
        ContentFactoryRun.objects.bulk_create([ContentFactoryRun(organization=org, domain=org.domain,
            run_id=f"pending-{org.pk}", workflow="article_generation", status="blocked",
            run_request={"self_heal_policy_v1": {"version": 1, "cohort": "p2", "failure_policy": "v2"}},
            result={"error_code": "UNKNOWN_SYNTHETIC_FAILURE"}) for org in orgs])
        started = time.monotonic()
        from . import self_heal_sweeps
        timings = {}
        original = self_heal_sweeps._runner
        def measured(module, function):
            runner = original(module, function)
            if runner is None:return None
            def invoke(*args, **kwargs):
                before = time.monotonic()
                value = runner(*args, **kwargs)
                timings[module + "." + function] = time.monotonic() - before
                return value
            return invoke
        with patch.object(self_heal_sweeps, "_runner", side_effect=measured):
            result = run_self_heal_sweeps(now=self.now)
        elapsed = time.monotonic() - started
        print("p2_tick_benchmark " + json.dumps({"seconds": elapsed, "timings": timings}, sort_keys=True))
        self.assertNotIn("missing", result.values())
        self.assertNotIn("error", result.values())
        self.assertLess(elapsed, 2.0, timings)
        self.assertEqual(result["staff_alert_rules"]["organizations"], 500)
        self.assertEqual(OrganizationContentConfig.objects.filter(organization_id__in=[org.pk for org in orgs], pillar_strategy__has_key="ops_alerts").count(), 500)

    @override_settings(MY_STARTUP_TEAM_DOMAIN_AUTO_JOIN_ENABLED=False)
    def test_real_team_request_identity_approval_and_removed_recipient_composition(self):
        from founder_tools import startup_team as team
        member = User.objects.create_user(email="actual@member.synthetic.test", first_name="Jo", email_verified_at=self.now)
        reference = team.issue_join_reference(user=member, organization=self.org)
        team.request_join(user=member, join_reference=reference)
        identifiers = team.pending_request_ids(self.org)
        self.assertEqual(len(identifiers), 1)
        transitions.run_transition_sweep(now=timezone.now(), limit=500)
        self.assertEqual([p["to"] for p, _ in self.sent], [[self.owner.email]])
        team.decide_request(organization=self.org, user=self.owner, request_id=identifiers[0], decision="approve")
        transitions.drain(timezone.now())
        self.assertEqual(self.sent[-1][0]["to"], [member.email])
        self.sent.clear()
        run = self.ready()
        self.assertEqual(self.reserve(run), 4)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        row = next(row for row in config.pillar_strategy["startup_team"]["members"] if row["user_id"] == member.pk)
        team.update_member(organization=self.org, user=self.owner, member_id=row["memberId"], remove=True)
        transitions.drain(timezone.now())
        self.assertEqual([p["to"] for p, _ in self.sent], [[self.owner.email]])
