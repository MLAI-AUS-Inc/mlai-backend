"""Welcome draw boundaries, independent review, history and concurrent caps."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import close_old_connections, connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat import arcade
from community_chat.arcade_models import ArcadeAccount, ArcadeBusiness, ArcadeVerification
from founder_tools.models import StartupMembership, VibeRaisingCompany
from organizations.models import Organization

FLAGS = {
    "COMMUNITY_CHAT_VOLUNTEER_COMMUNITY": "welcome-test",
    "MLAI_ARCADE_WELCOME_PERCENT": 100,
}
API = "/api/v1/community-chat/arcade/rounds/"


def member(name, **kwargs):
    return get_user_model().objects.create_user(
        email=f"{name}@arcade.example", email_verified_at=timezone.now(), **kwargs,
    )


def level(user, level_number):
    return arcade._earn_round(
        user, f"test-level:{user.pk}:{level_number}", {"trigger": "level", "level": level_number},
        metadata={"arcade_source": {"scope": 0}},
    )


def review(user, actor, row, **options):
    client = APIClient()
    client.force_authenticate(user)
    response = client.post(f"{API}{row.pk}/verification/")
    if response.status_code != 200:
        raise AssertionError(response.data)
    request = ArcadeVerification.objects.get(account__user=user)
    call_command("arcade_review", "approve", actor_id=actor.pk, id=request.pk,
                 evidence=f"review:evidence-{user.pk}", stdout=StringIO(), **options)
    return client


class WelcomeOddsTests(SimpleTestCase):
    def test_exact_welcome_buckets(self):
        results = Counter(arcade.draw_prize(welcome=True, bucket=bucket) for bucket in range(100))
        self.assertEqual(results, {("codex_credits", 0): 20, ("event_ticket", 0): 12,
                                  ("roo_points", 10): 7, ("roo_points", 5): 19,
                                  ("roo_points", 1): 30, ("none", 0): 12})
        self.assertEqual(arcade.draw_prize(welcome=True, bucket=83), ("codex_credits", 0))
        self.assertEqual(arcade.draw_prize(welcome=True, bucket=84), ("event_ticket", 0))
        self.assertEqual(arcade.draw_prize(welcome=True, bucket=88), ("none", 0))

        with_passes = Counter(
            arcade.draw_prize(welcome=True, passes=True, bucket=bucket)
            for bucket in range(100)
        )
        self.assertEqual(with_passes, {("codex_credits", 0): 20, ("event_ticket", 0): 12,
                                      ("roo_points", 10): 7, ("roo_points", 5): 19,
                                      ("roo_points", 1): 6, ("mentorship", 0): 15,
                                      ("security_scan", 0): 1, ("coworking", 0): 20})


@override_settings(**FLAGS)
class WelcomePolicyTests(TestCase):
    def test_only_first_two_reveals_and_replay(self):
        user, staff = member("early"), member("admin", is_staff=True, is_superuser=True)
        first, second, third = [level(user, index) for index in range(1, 4)]
        client = review(user, staff, first)
        self.assertEqual(client.get(API).data["rounds"][0]["policy"]["welcomeOdds"]["codex"], 20)
        with patch.object(arcade.secrets, "randbelow", return_value=69), patch(
            "community_chat.arcade_inventory.reserve_prize", return_value=None,
        ) as reserve:
            for row in (second, first):
                endpoint = f"{API}{row.pk}/spin/"
                first_response = client.post(endpoint)
                self.assertEqual(first_response.data["points"], 5)
                self.assertEqual(client.post(endpoint).data, first_response.data)
            self.assertEqual(client.post(f"{API}{third.pk}/spin/").data["prize"], "none")
        self.assertEqual(reserve.call_count, 2)
        self.assertEqual(ArcadeAccount.objects.get(user=user).participant.played, 2)

    def test_previous_acknowledged_round_and_unknown_or_fake_startup(self):
        user, staff = member("returning"), member("staff", is_staff=True, is_superuser=True)
        old, welcome, standard = [level(user, index) for index in range(1, 4)]
        old.status = "acknowledged"
        old.metadata["prize"] = "none"
        old.save(update_fields=("status", "metadata"))
        client = review(user, staff, welcome)
        fake_org = Organization.objects.create(name="Unverified", domain="copy.example")
        VibeRaisingCompany.objects.create(
            organization=fake_org, name="Unverified", domain="copy.example", abn="12345678901",
            membership_policy=VibeRaisingCompany.SHARED_ACCESS,
        )
        fake = arcade.earn_pulse_round(user, 173, organization_id=fake_org.pk)
        self.assertEqual(client.post(f"{API}{fake.pk}/verification/").status_code, 400)
        with patch.object(arcade.secrets, "randbelow", side_effect=(69, 69, 0)), patch(
            "community_chat.arcade_inventory.reserve_prize", return_value=None,
        ) as reserve:
            self.assertEqual(arcade.spin(user, welcome.pk)["points"], 5)
            self.assertEqual(arcade.spin(user, standard.pk)["prize"], "none")
            self.assertEqual(arcade.spin(user, fake.pk)["points"], 5)
        reserve.assert_called_once()


@override_settings(**FLAGS)
class WelcomeConcurrentTests(TransactionTestCase):
    @skipUnless(connection.vendor == "postgresql", "requires PostgreSQL row locks")
    def test_cofounders_cannot_consume_the_same_last_slot(self):
        staff = member("reviewer", is_staff=True, is_superuser=True)
        founders = [member(f"founder{i}") for i in range(2)]
        org = Organization.objects.create(name="Verified", domain="verified.example")
        company = VibeRaisingCompany.objects.create(
            organization=org, name="Verified", domain=org.domain,
            membership_policy=VibeRaisingCompany.SHARED_ACCESS,
        )
        rounds = []
        for user in founders:
            StartupMembership.objects.create(company=company, user=user, joined_at=timezone.now(), source="creation")
            row = arcade.earn_pulse_round(user, user.pk + 300, organization_id=org.pk)
            review(user, staff, row, business="review:verified-company")
            rounds.append(row)
        ArcadeBusiness.objects.update(welcome_used=1)
        barrier = Barrier(2, timeout=10)

        def play(row):
            close_old_connections()
            try:
                barrier.wait()
                return arcade.spin(row.actor, row.pk)["prize"]
            finally:
                connections.close_all()

        with patch.object(arcade.secrets, "randbelow", return_value=69), patch(
            "community_chat.arcade_inventory.reserve_prize", return_value=None,
        ):
            with ThreadPoolExecutor(max_workers=2) as workers:
                self.assertCountEqual(workers.map(play, rounds), ["roo_points", "none"])
        self.assertEqual(ArcadeBusiness.objects.get().welcome_used, 2)
