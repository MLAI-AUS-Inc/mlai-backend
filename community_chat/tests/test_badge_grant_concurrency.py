"""Real PostgreSQL race tests for badge grants on isolated connections and synthetic data."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from community_chat.volunteer.badges import catalogue, keys
from community_chat.volunteer.badges.catalogue import normalise
from community_chat.volunteer.badges.grants import grant_badge, grant_tier
from community_chat.volunteer.models import VolunteerSourceReceipt

SCOPE = "badge-concurrency-tests"
TIERED = "test.tiered"


@skipUnless(connection.vendor == "postgresql", "PostgreSQL row-lock concurrency test")
@override_settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=SCOPE)
class BadgeGrantConcurrencyTests(TransactionTestCase):
    def setUp(self):
        rows = dict(catalogue.badge_catalogue.__wrapped__())
        rows[TIERED] = normalise(dict(id=TIERED, name="Tier test", track="Events", criterion="Did things",
                                      mode="auto", rule="events.test_rule", tiers=[1, 5]))
        rules = {"events.test_rule": SimpleNamespace(id="events.test_rule", version=1, badge_ids=(TIERED,))}
        for patcher in (mock.patch.object(catalogue, "badge_catalogue", return_value=rows),
                        mock.patch.object(catalogue, "registry", return_value=rules)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.member = get_user_model().objects.create_user(email="badge-race@example.test")
        self.awarded_on = timezone.now().date() - timedelta(days=1)

    def race(self, call, workers=2):
        barrier = Barrier(workers)

        def run(_):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                with transaction.atomic():
                    return call().status
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return sorted(pool.map(run, range(workers)))

    def test_two_grants_give_one_row(self):
        statuses = self.race(lambda: grant_badge(
            self.member, "event.lead", source="approval", awarded_on=self.awarded_on, evidence_ref="race:1",
            public_reason="Led the race-test workshop.",
        ))
        self.assertEqual(statuses, ["created", "exists"])
        self.assertEqual(VolunteerSourceReceipt.objects.filter(
            community=SCOPE, source_key=keys.grant_key(self.member.pk, "event.lead")).count(), 1)

    def test_two_tier_grants_give_one_base_and_one_tier(self):
        statuses = self.race(lambda: grant_tier(
            self.member, TIERED, 5, source="auto", awarded_on=self.awarded_on, evidence_ref="race:2",
            public_reason="Turned up to several things.", rule_id="events.test_rule", rule_version=1,
        ))
        self.assertEqual(statuses, ["created", "exists"])
        rows = VolunteerSourceReceipt.objects.filter(community=SCOPE)
        self.assertEqual(sorted(rows.values_list("kind", flat=True)), [keys.GRANT_KIND, keys.TIER_KIND])


@skipUnless(connection.vendor == "postgresql", "PostgreSQL row-lock concurrency test")
@override_settings(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=SCOPE)
class NativeBadgeLinkConcurrencyTests(TransactionTestCase):
    def test_link_and_concurrent_source_capture_settle_on_one_member(self):
        from uuid import uuid4
        from community_chat.models import CommunityChatDevice
        from community_chat.volunteer.badges.relay_facts import ingest
        from core.slack_founder_links import create_slack_founder_link_request, complete_slack_founder_link

        User = get_user_model()
        alias = User.objects.create_user(email="native-alias@example.test", slack_id="UNATIVERACE")
        founder = User.objects.create_user(email="native-founder@example.test")
        _, token = create_slack_founder_link_request(alias)
        then = timezone.now() - timedelta(minutes=10)
        device = CommunityChatDevice.objects.create(user=alias, public_key="a" * 64, status="verified", verified_at=then)
        CommunityChatDevice.objects.filter(pk=device.pk).update(created_at=then)
        room = str(uuid4())
        body = dict(community=SCOPE, channel_id=room, kind=9, action="post", event_id="1" * 64,
                    subject_id="1" * 64, signer_pubkey=device.public_key, occurred_at=timezone.now().isoformat())
        barrier = Barrier(2)

        def parallel(call):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return call()
            finally:
                connection.close()

        with self.settings(COMMUNITY_CHAT_BADGE_RELAY_CHANNELS={room: {"public_from": then.isoformat()}}):
            with ThreadPoolExecutor(max_workers=2) as workers:
                link = workers.submit(parallel, lambda: complete_slack_founder_link(token, founder_user=founder))
                fact = workers.submit(parallel, lambda: ingest(body))
                self.assertEqual(link.result(timeout=15).status, "linked")
                self.assertEqual(fact.result(timeout=15), "recorded")
            self.assertEqual(ingest(body), "exists")
        self.assertEqual(VolunteerSourceReceipt.objects.get(source__event_id=body["event_id"]).actor_id, founder.pk)
