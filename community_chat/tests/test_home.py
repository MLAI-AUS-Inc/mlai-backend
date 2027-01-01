import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as datetime_timezone
from queue import Queue
from threading import Event
from time import monotonic
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from community_chat.account_sessions import issue_account_session
from community_chat.authentication import USAGE_TOKEN_PREFIX
from community_chat.home_views import CommunityHomeView
from community_chat.models import (
    CommunityChatEmailCodeChallenge,
    TokenUsageAccount,
)
from community_chat.tests.test_account_profiles import credentials_for
from community_chat.volunteer import services as volunteer_services
from roo.models import PointsAccount, RewardsCatalog, Task, TaskAssignment


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row and foreign-key locks")
@override_settings(
    COMMUNITY_CHAT_SIGNUP_ENABLED=True,
    COMMUNITY_CHAT_MEMBERSHIP_POLICY_VERSION="test-v1",
    COMMUNITY_CHAT_ALLOWED_ORIGINS=["https://chat.mlai.au"],
    COMMUNITY_CHAT_VOLUNTEER_ENABLED=True,
)
class CommunityHomeFirstLoginConcurrencyTests(TransactionTestCase):
    def test_first_home_and_volunteer_journey_share_one_empty_points_account(self):
        member = get_user_model().objects.create_user(
            email="first-home@example.test", email_verified_at=timezone.now(),
        )
        token = credentials_for(member, web=True).access_token

        def client():
            api = APIClient(raise_request_exception=False)
            api.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
            return api

        api = client()
        onboarding = reverse("community_chat_onboarding")
        basics = api.put(onboarding, {
            "step": "basics", "first_name": "New", "last_name": "Member",
            "adult_confirmed": True, "accept_rules": True, "policy_version": "test-v1",
        }, format="json")
        self.assertEqual(basics.status_code, 200, basics.data)
        admission = api.put(onboarding, {
            "step": "complete", "skip_personalisation": True,
        }, format="json")
        self.assertEqual(admission.status_code, 200, admission.data)
        self.assertEqual(admission.data["onboarding"]["status"], "approved")
        accounts = PointsAccount.objects.filter(user=member)
        self.assertFalse(accounts.exists())

        home_url = reverse("community_chat_home")
        journey_url = "/api/v1/community-chat/volunteer/journey/"
        journey_locked_member = Event()
        home_finished = Event()
        home_backend_pid = Queue(maxsize=1)
        get_home = CommunityHomeView.get
        state_for = volunteer_services.state_for

        def record_home_connection(view, request):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                home_backend_pid.put_nowait(cursor.fetchone()[0])
            return get_home(view, request)

        def wait_for_home(user):
            # Journey already holds FOR UPDATE on the member. Let Home reach its
            # first wallet write while Journey's transaction still owns that lock.
            journey_locked_member.set()
            pid = home_backend_pid.get(timeout=10)
            deadline = monotonic() + 10
            with connection.cursor() as cursor:
                while not home_finished.is_set() and monotonic() < deadline:
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break
                    home_finished.wait(0.01)
                else:
                    self.assertTrue(home_finished.is_set(), "Home never reached the member lock")
            return state_for(user)

        def request(url):
            try:
                if url == home_url:
                    self.assertTrue(journey_locked_member.wait(10), "Journey never locked the member")
                return client().get(url)
            finally:
                if url == home_url:
                    home_finished.set()
                connections.close_all()

        with (
            patch.object(CommunityHomeView, "get", record_home_connection),
            patch.object(volunteer_services, "state_for", side_effect=wait_for_home),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            home = pool.submit(request, home_url)
            journey = pool.submit(request, journey_url)
            concurrent_responses = {home_url: home.result(timeout=25), journey_url: journey.result(timeout=25)}

        for url, response in concurrent_responses.items():
            error = response.exc_info[1] if response.exc_info else None
            cause = getattr(error, "__cause__", None) or error
            sqlstate = getattr(cause, "sqlstate", None)
            self.assertEqual(response.status_code, 200, f"{url} failed ({sqlstate}): {cause}")
            if url == home_url:
                self.assertEqual(response.data["points"]["balance"], 0)
            else:
                self.assertEqual(response.data["wallet_balance"], "0")

        self.assertEqual(accounts.count(), 1)
        account = accounts.get()
        self.assertEqual(account.balance, 0)
        self.assertEqual(account.balance_microroo, 0)

        retry = api.get(home_url)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.data["points"]["balance"], 0)
        self.assertEqual(accounts.count(), 1)
        account.refresh_from_db()
        self.assertEqual(account.balance, 0)
        self.assertEqual(account.balance_microroo, 0)


class CommunityHomeTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="home-member@example.com",
            first_name="Home",
            last_name="Member",
            slack_id="UHOME",
        )
        challenge = CommunityChatEmailCodeChallenge.objects.create(
            user=self.user,
            email_digest="a" * 64,
            code_digest="b" * 64,
            client_id="mlai-chat-web",
            installation_id=uuid.uuid4(),
            origin="https://chat.mlai.au",
            platform="web",
            device_name="Chrome",
            public_key="c" * 64,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        credentials = issue_account_session(self.user, challenge)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {credentials.access_token}"
        )
        self.url = reverse("community_chat_home")

        PointsAccount.objects.create(
            user=self.user,
            balance=17,
            earned_balance=17,
            lifetime_earned=25,
            balance_microroo=17_000_000,
            earned_balance_microroo=17_000_000,
            lifetime_earned_microroo=25_000_000,
            microroo_initialized=True,
        )

    @override_settings(MENTOR_BOOKING_ENABLED=True)
    def test_home_exposes_enabled_mentor_booking(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["feature_flags"]["mentor_booking"])

    @override_settings(COMMUNITY_CHAT_ROO_PUBLIC_KEY="AB" * 32)
    def test_home_returns_only_configured_roo_public_identity(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["roo_public_key"], "ab" * 32)

    @override_settings(COMMUNITY_CHAT_ROO_PUBLIC_KEY="not-a-public-key")
    def test_invalid_roo_configuration_does_not_create_a_chat_target(self):
        response = self.client.get(self.url)
        self.assertIsNone(response.data["roo_public_key"])

    def test_default_volunteer_journey_loads_without_enabling_awards(self):
        response = self.client.get("/api/v1/community-chat/volunteer/journey/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["feature_flags"]["enabled"])
        self.assertFalse(response.data["feature_flags"]["awards_enabled"])
        self.assertFalse(response.data["feature_flags"]["bonuses_enabled"])
        self.assertEqual(response.data["wallet_balance"], "17")
        self.assertIsNone(response.data["contribution_roo"])
        self.assertFalse(response.data["history_reconciled"])

    @override_settings(COMMUNITY_CHAT_VOLUNTEER_ENABLED=False)
    def test_operator_can_still_pause_volunteer(self):
        response = self.client.get("/api/v1/community-chat/volunteer/journey/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data["error"], "volunteer_disabled")

    @override_settings(
        COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TMLAI",
        COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO",
    )
    def test_home_exposes_the_configured_public_roo_slack_target(self):
        response = self.client.get(self.url)
        self.assertEqual(response.data["roo_slack_user_id"], "UROO")
        with override_settings(ROO_SERVICE_URL="https://roo.test", ROO_PRIVATE_COMMAND_API_KEY="fixture"):
            self.assertTrue(self.client.get(self.url).data["roo_private_commands"])
        with override_settings(COMMUNITY_CHAT_RELAY_URL="wss://other.example.test"):
            self.assertIsNone(self.client.get(self.url).data["roo_slack_user_id"])

    @override_settings(
        COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID="TMLAI",
        COMMUNITY_CHAT_ROO_SLACK_USER_ID="UROO",
    )
    def test_home_tells_a_chat_only_member_roo_needs_a_slack_link(self):
        response = self.client.get(self.url)
        self.assertEqual(response.data["roo_requests"], "slack_not_linked")
        with override_settings(COMMUNITY_CHAT_RELAY_URL="wss://other.example.test"):
            self.assertIsNone(self.client.get(self.url).data["roo_requests"])

    def task(self, title, **overrides):
        values = {
            "title": title,
            "description": f"Description for {title}",
            "created_by_user_id": "UADMIN",
            "status": "open",
            "visibility": "volunteer",
            "volunteer_ready": True,
            "points": 4,
            "points_estimate": 4,
            "points_min": 3,
            "points_max": 5,
        }
        values.update(overrides)
        return Task.objects.create(**values)

    @override_settings(
        ROO_POINTS_MONTHLY_UPDATE_REWARD=10,
        MEETING_ROOM_BOOKING_ENABLED=True,
    )
    def test_returns_own_balance_claimable_work_and_in_stock_rewards(self):
        visible = self.task("Help at an event", source_url="https://example.com/help")
        self.task("Internal planning", visibility="internal")
        self.task("Not published", volunteer_ready=False)
        claimed = self.task("Already claimed")
        TaskAssignment.objects.create(
            task=claimed,
            assigned_user=self.user,
            assigned_to_slack_id="UHOME",
            status="claimed",
            claimed_at=timezone.now(),
        )
        self.task("Past deadline", due_date=timezone.localdate() - timedelta(days=1))

        RewardsCatalog.objects.create(
            code="DAY_PASS",
            name="Coworking day pass",
            cost_points=4,
            stock_remaining=3,
        )
        RewardsCatalog.objects.create(
            code="UNLIMITED",
            name="Unlimited reward",
            cost_points=20,
            stock_remaining=None,
        )
        RewardsCatalog.objects.create(
            code="SOLD_OUT",
            name="Sold out",
            cost_points=1,
            stock_remaining=0,
        )
        RewardsCatalog.objects.create(
            code="INACTIVE",
            name="Inactive",
            cost_points=1,
            is_active=False,
            stock_remaining=10,
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            set(response.data),
            {"points", "earn_actions", "rewards", "feature_flags", "roo_public_key", "roo_slack_user_id", "roo_requests", "roo_private_commands"},
        )
        self.assertEqual(
            response.data["points"],
            {
                "balance": 17,
                "available_microroo": 17_000_000,
                "perks_available_microroo": 17_000_000,
                "tools_available_microroo": 17_000_000,
                "tools_paused": False,
                "earned_balance": 17,
                "purchased_topup_balance": 0,
                "lifetime_earned": 25,
                "lifetime_spent": 0,
            },
        )
        self.assertEqual(
            [action["id"] for action in response.data["earn_actions"]],
            ["intro", "monthly_update", "boost_startup", "helpful_answer", f"task:{visible.task_code}"],
        )
        self.assertEqual(response.data["earn_actions"][0]["points"], 4)
        self.assertEqual(response.data["earn_actions"][1]["points"], 10)
        update_description = response.data["earn_actions"][1]["description"]
        self.assertIn("publish without an ABN", update_description)
        self.assertIn("one reward per ABN per Melbourne calendar month across all profiles", update_description)
        self.assertIn("10 Roo points if you share publicly or with the MLAI committee and approved mentors", update_description)
        self.assertIn("5 Roo points, including for private updates", update_description)
        self.assertIn("Only shared updates unlock discounts", update_description)
        self.assertIn("30 days from first approval", update_description)
        self.assertEqual(
            response.data["earn_actions"][4]["command"],
            f"@Roo task claim {visible.task_code}",
        )
        rewards = {
            reward["code"]: reward for reward in response.data["rewards"]
        }
        self.assertIn("DAY_PASS", rewards)
        self.assertIn("UNLIMITED", rewards)
        self.assertNotIn("SOLD_OUT", rewards)
        self.assertNotIn("INACTIVE", rewards)
        self.assertTrue(rewards["DAY_PASS"]["can_afford"])
        self.assertFalse(rewards["UNLIMITED"]["can_afford"])
        self.assertEqual(
            response.data["feature_flags"],
            {
                "link_love": False,
                "meeting_rooms": True,
                "coworking_booking": False,
                "event_discounts": False,
                "mentor_booking": False,
            },
        )

    def test_wallet_uses_the_same_holds_for_tools_and_community_perks(self):
        PointsAccount.objects.filter(user=self.user).update(
            balance=80, earned_balance=50, purchased_topup_balance=30,
            balance_microroo=80_750_000, earned_balance_microroo=50_750_000,
            purchased_topup_balance_microroo=30_000_000, digital_balance_microroo=20_000_000,
        )
        RewardsCatalog.objects.create(code="WALLET_DAY", name="Day pass", cost_points=81)
        for coding, events, available in (
            (0, 0, 100_750_000),
            (5_250_000, 3_000_000, 92_500_000),
            (25_000_000, 3_000_000, 72_750_000),
        ):
            with self.subTest(coding=coding), patch(
                "roo.services.PointsService._reservation_totals", return_value=(coding, events),
            ) as holds:
                result = self.client.get(self.url).data
                holds.assert_called_once()
                points = result["points"]
                self.assertEqual(points["balance"], available // 1_000_000)
                self.assertEqual(points["available_microroo"], available)
                self.assertEqual(points["perks_available_microroo"], available)
                self.assertEqual(points["tools_available_microroo"], available)
                self.assertFalse(points["tools_paused"])
                day = next(row for row in result["rewards"] if row["code"] == "WALLET_DAY")
                self.assertEqual(day["can_afford"], available >= 81_000_000)

    def test_reversed_store_credit_reduces_the_available_balance_once(self):
        PointsAccount.objects.filter(user=self.user).update(digital_refund_debt_microroo=500_000)
        points = self.client.get(self.url).data["points"]
        self.assertEqual(points["available_microroo"], 16_500_000)
        self.assertEqual(points["perks_available_microroo"], 16_500_000)
        self.assertEqual(points["tools_available_microroo"], 16_500_000)
        self.assertFalse(points["tools_paused"])

    def test_response_does_not_expose_other_members_or_private_roo_fields(self):
        rival = get_user_model().objects.create_user(
            email="rival-secret@example.com",
            slack_id="URIVALSECRET",
        )
        PointsAccount.objects.create(
            user=rival,
            balance=999,
            balance_microroo=999_000_000,
            microroo_initialized=True,
        )
        self.task(
            "Public task",
            reviewer_slack_id="UREVIEWERSECRET",
            assigned_to_user_id="UASSIGNEESECRET",
            metadata={"private": "do-not-return"},
        )

        response = self.client.get(self.url)
        rendered = str(response.data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("rival-secret@example.com", rendered)
        self.assertNotIn("URIVALSECRET", rendered)
        self.assertNotIn("UREVIEWERSECRET", rendered)
        self.assertNotIn("UASSIGNEESECRET", rendered)
        self.assertNotIn("do-not-return", rendered)
        self.assertEqual(response.data["points"]["balance"], 17)

    @override_settings(ROO_POINTS_MONTHLY_UPDATE_REWARD=0)
    def test_disabled_monthly_update_reward_is_not_advertised(self):
        response = self.client.get(self.url)

        self.assertEqual(
            [action["id"] for action in response.data["earn_actions"]],
            ["intro", "boost_startup", "helpful_answer"],
        )

    @override_settings(
        TOKEN_USAGE_TIME_ZONE="Australia/Melbourne",
        ROO_POINTS_MONTHLY_UPDATE_REWARD=0,
    )
    def test_task_expiry_uses_the_configured_melbourne_calendar_day(self):
        # 00:30 on 2 January in Melbourne is still 1 January in UTC. A task
        # that expired on the Melbourne 1st must no longer be advertised.
        report_time = datetime(
            2026,
            1,
            1,
            13,
            30,
            tzinfo=datetime_timezone.utc,
        )
        expired = self.task("Expired in Melbourne", due_date=report_time.date())
        available = self.task(
            "Available in Melbourne",
            due_date=report_time.date() + timedelta(days=1),
        )

        with patch(
            "community_chat.token_usage.timezone.now",
            return_value=report_time,
        ):
            response = self.client.get(self.url)

        action_ids = {
            action["id"] for action in response.data["earn_actions"]
        }
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(f"task:{expired.task_code}", action_ids)
        self.assertIn(f"task:{available.task_code}", action_ids)

    def test_requires_a_member_session_and_rejects_reporter_credentials(self):
        anonymous = APIClient().get(self.url)
        raw_token = USAGE_TOKEN_PREFIX + "reporter-only-token"
        TokenUsageAccount.objects.create(
            user=self.user,
            token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
        )
        reporter = APIClient().get(
            self.url,
            HTTP_AUTHORIZATION=f"Bearer {raw_token}",
        )

        self.assertEqual(anonymous.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(reporter.status_code, status.HTTP_401_UNAUTHORIZED)
