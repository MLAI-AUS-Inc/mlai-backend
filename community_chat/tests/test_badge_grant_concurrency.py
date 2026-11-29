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
