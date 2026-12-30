"""P1.9: the draft-ready outbox (IF-P1-11).

An article that is kept in MLAI Chat gets exactly one "Your draft is ready"
email (and one Chat DM when the founder has a verified device), however often
the sweeps run and even when a send is replayed. No other run has a row.
"""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from agent_runtime import native_crypto
from agent_runtime.webhook_transport import WebhookResponse
from community_chat.models import CommunityChatDevice, DeviceBindingStatus
from founder_articles import deletion, store
from founder_articles.runs import READY
from founder_articles.tests.sample import article
from workflow_runs.models import ContentFactoryRun

from . import founder_notification_outbox as outbox
from . import website_notification_transport as transport
from .founder_journey_sweeps import run_founder_journey_sweeps
from .founder_journey_testing import ALL_P1_FLAGS_ON, make_named_legacy_org, make_new_journey_org
from .models import ContentFactoryCallbackEvent
from .website_models import WebsiteConnection

KEY = "01" * 32  # Synthetic local signing fixture, never a deployed key.
DEVICE = native_crypto.public_key(native_crypto.signing_key("02" * 32))
DELIVERY = {"ARTICLES_GOAL_NOTIFIER_PRIVATE_KEY": KEY, "COMMUNITY_CHAT_RELAY_URL": "wss://chat.mlai.au",
            "RESEND_API_KEY": "synthetic", "RESEND_FROM_EMAIL": "Roo <notifications@example.test>",
            "COMMUNITY_CHAT_FRONTEND_URL": "https://chat.staging.example/"}
FLAGS = {**ALL_P1_FLAGS_ON, **DELIVERY}


class FakeProviders:
    """Resend deduplicates on Idempotency-Key; the relay deduplicates on event id."""

    def __init__(self):
        self.emails, self.email_keys, self.events, self.channel = [], {}, [], str(uuid4())

    def __call__(self, url, body, headers, **options):
        if url == "https://api.resend.com/emails":
            key = headers["Idempotency-Key"]
            self.emails.append((json.loads(body), key))
            self.email_keys.setdefault(key, str(uuid4()))
            return WebhookResponse(200, json.dumps({"id": self.email_keys[key]}).encode())
        event = json.loads(body)
        self.events.append(event)
        if event["kind"] == 41010:
            message = "response:" + json.dumps({"channel_id": self.channel, "created": False})
            return WebhookResponse(200, json.dumps({"accepted": True, "event_id": event["id"], "message": message}).encode())
        return WebhookResponse(200, json.dumps({"accepted": True, "event_id": event["id"], "message": "stored"}).encode())

    def messages(self):
        return [event for event in self.events if event["kind"] == 9]


def _draft(org, *, created_at=None, status="completed", requested_by=None, workflow="article_generation", kept=True, **asked):
    """An article's run, with the article that it handed over."""
    run = ContentFactoryRun.objects.create(
        run_id=f"run-{uuid4().hex[:12]}", workflow=workflow, domain=org.domain, organization=org, status=status,
        run_request={"delivery_mode": "content_only", "delivery_mode_confirmed": True, "saved_article": True, **asked,
                     **({"roo_points_requested_by_user_id": requested_by} if requested_by else {})},
        result={"delivery_mode": "content_only"})
    if kept:
        store.keep(run, article())
    if created_at is not None:
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=created_at)
        run.refresh_from_db()
    return run


def _rows():
    return ContentFactoryCallbackEvent.objects.filter(event_type__in=(outbox.EVENT_TYPE, outbox.BRANDED_EMAIL_EVENT_TYPE))


def _sweep(now=None, times=1):
    for _ in range(times):
        outbox.enqueue_ready_drafts(now)
        outbox.drain(now)


class DraftReadyEmailRenderingTests(SimpleTestCase):
    def test_sender_uses_the_format_pinned_to_the_callback(self):
        run = SimpleNamespace(run_id="draft-email-test", founder_article=SimpleNamespace(pk=uuid4()))
        company = SimpleNamespace(pk=uuid4())
        org = SimpleNamespace()
        user = SimpleNamespace(email="founder@example.test")
        with mock.patch("content_factory.founder_journey_p2.recipient_checks_enabled", return_value=False), \
                mock.patch.object(outbox, "post_email") as send:
            for event_type in (outbox.EVENT_TYPE, outbox.BRANDED_EMAIL_EVENT_TYPE):
                row = SimpleNamespace(event_type=event_type, event_id="draft-ready:1:draft-email-test:email")
                self.assertEqual(outbox._send(row, run, org, user, company), "sent")

        ((plain, first_id), _), ((branded, second_id), _) = send.call_args_list
        self.assertEqual((first_id, second_id), (run.run_id, run.run_id))
        self.assertIn("Review your draft", branded["html"])
        self.assertEqual(plain, {key: value for key, value in branded.items() if key != "html"})


class DraftReadyOutboxTests(TestCase):
    def setUp(self):
        self.built = make_new_journey_org()
        self.org, self.owner = self.built.organization, self.built.owner
        self.providers = FakeProviders()
        patcher = mock.patch.object(transport, "post_webhook", side_effect=self.providers)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _device(self, user=None):
        return CommunityChatDevice.objects.create(user=user or self.owner, public_key=DEVICE,
                                                  status=DeviceBindingStatus.VERIFIED, verified_at=timezone.now())

    @override_settings(**FLAGS)
    def test_one_email_for_an_article_even_when_replayed_and_without_a_website(self):
        self.assertFalse(WebsiteConnection.objects.filter(organization=self.org).exists())
        run = _draft(self.org, requested_by=self.owner.pk)
        with self.assertLogs("content_factory.founder_notification_outbox", "INFO") as logs:
            _sweep(times=2)
            # A worker that died after sending and before marking the row done.
            _rows().update(processed_at=None, claimed_at=None)
            _sweep()
        self.assertEqual(set(_rows().values_list("event_id", flat=True)),
                         {f"draft-ready:{self.org.pk}:{run.run_id}:email", f"draft-ready:{self.org.pk}:{run.run_id}:dm"})
        self.assertFalse(_rows().filter(processed_at__isnull=True).exists())
        keys = {key for _payload, key in self.providers.emails}
        self.assertEqual(keys, {f"articles-draft-ready/{run.run_id}"})
        self.assertEqual(len(self.providers.email_keys), 1)
        payload = self.providers.emails[0][0]
        self.assertEqual(payload["to"], [self.owner.email])
        self.assertEqual(payload["subject"], "Your draft is ready")
        self.assertTrue(payload["text"].startswith(f"{READY}\n\n"))
        self.assertIn("Review your draft", payload["html"])
        self.assertEqual(payload["from"], "MLAI <notifications@example.test>")
        self.assertEqual(self.providers.messages(), [])  # no verified device: the DM is skipped
        self.assertTrue(any(f"founder_draft_ready_sent org={self.org.pk} run={run.run_id} channel=email" in line
                            for line in logs.output))

    @override_settings(**FLAGS)
    def test_the_link_holds_only_ids_and_starts_with_the_chat_frontend(self):
        run = _draft(self.org)
        _sweep()
        link = self.providers.emails[0][0]["text"].split("\n\n")[-1]
        self.assertEqual(link, f"https://chat.staging.example/my-startup/articles/{run.founder_article.pk}?company_id={self.built.company.pk}")
        self.assertNotIn(self.owner.email, link)
        self.assertNotIn("@", link)
        self.assertNotIn("cohort", link)
        UUID(link.rsplit("=", 1)[1])

    @override_settings(**FLAGS)
    def test_the_dm_is_sent_once_to_verified_devices(self):
        self._device()
        run = _draft(self.org)
        _sweep(times=2)
        _rows().filter(event_id__endswith=":dm").update(processed_at=None, claimed_at=None)
        _sweep()
        messages = self.providers.messages()
        self.assertEqual(len({event["id"] for event in messages}), 1)
        self.assertIn(["h", self.providers.channel], messages[0]["tags"])
        self.assertIn(["p", DEVICE], messages[0]["tags"])
        self.assertIn(f"/my-startup/articles/{run.founder_article.pk}?company_id=", messages[0]["content"])
        self.assertTrue(messages[0]["content"].startswith(f"Your draft is ready\n\n{READY}\n\n"))

    @override_settings(**FLAGS)
    def test_the_run_starter_gets_it_and_the_owner_is_the_fallback(self):
        from core.models import User
        from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
        member = User.objects.create_user(email=f"member-{uuid4().hex[:6]}@synthetic.example.test")
        profile = VibeRaisingProfile.objects.create(user=member, role=VibeRaisingProfile.ROLE_FOUNDER)
        VibeRaisingCompany.objects.create(profile=profile, organization=self.org, name="Member", domain=self.org.domain)
        stranger = User.objects.create_user(email=f"stranger-{uuid4().hex[:6]}@synthetic.example.test")
        _draft(self.org, requested_by=member.pk)
        _draft(self.org, requested_by=stranger.pk)
        _sweep()
        self.assertEqual(sorted(payload["to"][0] for payload, _ in self.providers.emails), sorted([member.email, self.owner.email]))

    @override_settings(**FLAGS)
    def test_what_is_old_unfinished_deleted_or_told_elsewhere_is_not_announced(self):
        _draft(self.org, created_at=timezone.now() - timedelta(hours=49))
        _draft(self.org, workflow="article_revision")
        _draft(self.org, status="running", kept=False)
        _draft(self.org, kept=False)  # From before articles were kept in MLAI Chat.
        # Asked for in a daily research letter, whose own channels say when it is ready.
        _draft(self.org, notification_context={"automation_id": "7", "channel_type": "email"})
        deletion.delete(_draft(self.org).founder_article)
        _sweep()
        self.assertFalse(_rows().exists())
        self.assertEqual(self.providers.emails, [])

    @override_settings(**FLAGS)
    def test_an_article_that_goes_before_its_letter_does_is_not_told(self):
        deleted, gone = _draft(self.org), _draft(self.org)
        outbox.enqueue_ready_drafts()
        self.assertEqual(_rows().count(), 4)
        deletion.delete(deleted.founder_article)
        gone.founder_article.delete()
        outbox.drain()
        self.assertEqual(self.providers.emails, [])
        self.assertFalse(_rows().filter(processed_at__isnull=True).exists())

    @override_settings(**FLAGS)
    def test_a_transient_provider_failure_backs_off_and_a_permanent_one_stops(self):
        run = _draft(self.org)
        outbox.enqueue_ready_drafts()
        start = timezone.now()
        with mock.patch.object(transport, "post_webhook", return_value=WebhookResponse(503, b"{}")) as failing:
            self.assertEqual(outbox.drain(start)["retry"], 1)
            failing.reset_mock()
            # The next minute's tick does not pick the row again.
            outbox.drain(start + timedelta(minutes=1))
            failing.assert_not_called()
        email = _rows().get(event_id__endswith=":email")
        self.assertIsNone(email.processed_at)
        self.assertIsNotNone(email.claimed_at)
        outbox.drain(start + timedelta(minutes=1))
        self.assertEqual(self.providers.emails, [])
        outbox.drain(start + outbox.RETRY_MIN_DELAY + timedelta(seconds=1))
        self.assertEqual(len(self.providers.emails), 1)
        self.assertEqual(self.providers.emails[0][1], f"articles-draft-ready/{run.run_id}")
        other = _draft(self.org)
        outbox.enqueue_ready_drafts()
        with mock.patch.object(transport, "post_webhook", return_value=WebhookResponse(422, b"{}")):
            outbox.drain()
        self.assertIsNotNone(_rows().get(event_id=f"draft-ready:{self.org.pk}:{other.run_id}:email").processed_at)

    @override_settings(**FLAGS)
    def test_an_unexpected_error_also_backs_off(self):
        _draft(self.org)
        outbox.enqueue_ready_drafts()
        start = timezone.now()
        with mock.patch.object(outbox, "_send", side_effect=RuntimeError("boom")) as send:
            outbox.drain(start)
            calls = send.call_count
            outbox.drain(start + timedelta(minutes=1))
            self.assertEqual(send.call_count, calls)
        self.assertFalse(_rows().filter(processed_at__isnull=False).exists())

    def test_the_retry_delay_grows_with_the_row_age_between_its_bounds(self):
        now = timezone.now()
        row = ContentFactoryCallbackEvent(event_id="x", created_at=now)
        self.assertEqual(outbox.retry_delay(row, now), outbox.RETRY_MIN_DELAY)
        row.created_at = now - timedelta(minutes=40)
        self.assertEqual(outbox.retry_delay(row, now), timedelta(minutes=20))
        row.created_at = now - timedelta(hours=10)
        self.assertEqual(outbox.retry_delay(row, now), outbox.RETRY_MAX_DELAY)

    @override_settings(**FLAGS)
    def test_a_slow_drain_stops_claiming_rows_after_its_time_budget(self):
        _draft(self.org)
        _draft(self.org)
        outbox.enqueue_ready_drafts()
        ticks = iter([0, 0, outbox.DRAIN_SECONDS + 1] + [outbox.DRAIN_SECONDS + 1] * 10)
        result = outbox.drain(clock=lambda: next(ticks))
        self.assertEqual(result["deferred"], 3)
        self.assertEqual(_rows().filter(processed_at__isnull=True, claimed_at__isnull=True).count(), 3)
        outbox.drain()
        self.assertFalse(_rows().filter(processed_at__isnull=True).exists())
        self.assertEqual(len(self.providers.emails), 2)

    @override_settings(**FLAGS)
    def test_the_minute_sweeps_run_both_functions(self):
        _draft(self.org)
        result = run_founder_journey_sweeps()
        self.assertEqual(result["sweeps"]["content_factory.founder_notification_outbox:enqueue_ready_drafts"], "completed")
        self.assertEqual(result["sweeps"]["content_factory.founder_notification_outbox:drain"], "completed")
        self.assertEqual(len(self.providers.emails), 1)

    def test_can_notify_truth_table(self):
        older = make_named_legacy_org("vyavos", marker=True, domain=f"vy-{uuid4().hex[:6]}.example.test")
        no_email = type("NoEmail", (), {"email": ""})()
        cases = (
            (FLAGS, self.org, self.owner, True),
            ({**FLAGS, "RESEND_API_KEY": ""}, self.org, self.owner, False),
            (FLAGS, self.org, no_email, False),
            (FLAGS, self.org, None, False),
            (FLAGS, older.organization, older.owner, True),
            (FLAGS, None, self.owner, False),
        )
        for flags, org, user, expected in cases:
            with self.subTest(org=getattr(org, "domain", None), user=getattr(user, "email", None), flags=flags is FLAGS), \
                    override_settings(**flags):
                self.assertIs(outbox.can_notify(org, user), expected)

    def test_every_event_id_is_under_100_characters(self):
        for run_id in ("run-abc", str(uuid4()), "r" * 100):
            for channel in outbox.CHANNELS:
                with self.subTest(run_id=run_id[:10], channel=channel):
                    value = outbox.event_id(2_147_483_647, run_id, channel)
                    self.assertLess(len(value), 100)
                    self.assertTrue(value.startswith("draft-ready:") and value.endswith(":" + channel))
        self.assertEqual(outbox.event_id(7, "run-abc", "email"), "draft-ready:7:run-abc:email")
