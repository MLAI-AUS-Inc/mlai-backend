"""Exercise real account authentication, URL routing and reward policy without a database."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from community_chat import theme_registry as registry, theme_rewards as rewards, theme_views
from community_chat.account_sessions import ACCESS_TOKEN_PREFIX
from community_chat.volunteer.credits import NOT_LEVEL, classify
from roo.models import Ledger
from roo.services import PointsService

ROOT = "/api/v1/community-chat/"
ACCEPT = ROOT + "admin/themes/paper-moon/accept/"
ADOPT = ROOT + "account/theme-adoptions/"
SELECTION = {"theme_id": "paper-moon"}


def member(pk, *, admin=False):
    return SimpleNamespace(
        pk=pk, community_chat_profile_id=UUID(int=pk), is_authenticated=True,
        is_active=True, auth_version=1, is_superuser=admin, email_verified_at=timezone.now(),
    )


@override_settings(
    CACHES={**settings.CACHES, "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="chat.example",
)
class ThemeRewardTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.creator = member(1)
        self.reviewer = member(2, admin=True)
        self.adopter = member(3)
        self.users = [self.creator, self.reviewer, self.adopter, member(4)]
        self.release = registry.ShippedTheme(
            "paper-moon", self.creator.community_chat_profile_id, "chat.example",
            "f" * 40, frozenset({"web", "ios"}),
        )
        self.enterContext(patch.object(registry, "SHIPPED_THEMES", (self.release,)))
        self.login = self.enterContext(patch("community_chat.authentication.authenticate_access_token"))
        self.enterContext(patch("community_chat.onboarding.require_community_access"))
        self.admin_device = self.enterContext(patch("community_chat.admin_access.has_verified_installation", return_value=True))
        self.device = self.enterContext(patch.object(rewards, "has_verified_installation", return_value=True))
        self.banned = self.enterContext(patch.object(rewards, "account_is_banned", return_value=False))
        self.access = self.enterContext(patch.object(rewards, "has_community_access", return_value=True))
        admins = self.enterContext(patch("roo.permissions.PointsAdmin.objects"))
        admins.filter.return_value.order_by.return_value.values_list.return_value.first.return_value = None
        locks = self.enterContext(patch.object(rewards.User.objects, "select_for_update"))
        locks.return_value.filter.return_value.order_by.return_value = self.users

        # The repository's DB-free runner disallows transaction creation. Keep
        # the service body and replace only the transaction boundary and I/O.
        for method in ("accept_theme", "record_adoption"):
            self.enterContext(patch.object(theme_views, method, getattr(rewards, method).__wrapped__))
        self.credits = {}
        self.audit = self.enterContext(patch.object(rewards.CrmAuditEvent.objects, "create"))
        self.wallet = self.enterContext(patch.object(PointsService, "award", side_effect=self.credit))
        self.enterContext(patch.object(Ledger.objects, "filter", side_effect=self.find))

    def find(self, *, idempotency_key):
        return SimpleNamespace(first=lambda: self.credits.get(idempotency_key))

    def credit(self, **kwargs):
        key = kwargs["idempotency_key"]
        self.assertNotIn(key, self.credits)
        receipt = SimpleNamespace(
            **kwargs, pk=len(self.credits) + 1, kind="EARN", user_id=kwargs["user"].pk,
            delta_microroo=PointsService.roo_to_microroo(kwargs["delta"]),
        )
        self.credits[key] = receipt
        return receipt, True

    def post(self, member, path=ADOPT, data=SELECTION, *, platform="web"):
        headers = {}
        if member:
            self.login.return_value = SimpleNamespace(
                user=member, user_id=member.pk, auth_version=1, platform=platform, public_key="d" * 64,
                installation_id=uuid4(), name="test", client_id="mlai-chat-web", origin="https://chat.example",
            )
            headers["HTTP_AUTHORIZATION"] = "Bearer " + ACCESS_TOKEN_PREFIX + "test"
        request = APIRequestFactory().post(path, data, format="json", **headers)
        match = resolve(path)
        return match.func(request, **match.kwargs)

    def accept(self):
        response = self.post(self.reviewer, ACCEPT, {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"accepted": True, "awarded": True})

    def test_one_approval_and_one_credit_per_other_account_across_devices(self):
        self.assertTrue(Ledger._meta.get_field("idempotency_key").unique)
        self.assertEqual(self.post(self.adopter).status_code, 404)
        self.wallet.assert_not_called()
        self.accept()
        self.assertEqual(self.post(self.reviewer, ACCEPT, {}).data, {"accepted": True, "awarded": False})
        self.audit.assert_called_once()
        self.assertIs(self.audit.call_args.kwargs["actor"], self.reviewer)
        self.assertEqual(self.audit.call_args.kwargs["detail"]["ledger_id"], 1)
        self.assertEqual(self.post(self.creator).data, {"recorded": False})
        for platform in ("web", "ios", "web"):
            response = self.post(self.adopter, platform=platform)
            self.assertEqual(response.data, {"recorded": True})
            self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(self.post(self.users[3]).data, {"recorded": True})
        self.assertEqual([row.delta for row in self.credits.values()], [12, 1, 1])
        for key, row in self.credits.items():
            self.assertIs(row.user, self.creator)
            self.assertEqual(classify(row)[0], NOT_LEVEL)
            self.assertNotIn(str(self.adopter.community_chat_profile_id), key)
            self.assertLessEqual(len(key), 255)

    def test_registry_and_wallet_approval_are_both_required(self):
        self.accept()
        for invalid in ((), (self.release, self.release), (replace(self.release, community="other"),)):
            with self.subTest(invalid=invalid), patch.object(registry, "SHIPPED_THEMES", invalid):
                self.assertEqual(self.post(self.adopter).status_code, 404)
                self.assertEqual(self.post(self.reviewer, ACCEPT, {}).status_code, 404)
        for slug in ("relaxed", "mlai", "kindness", "unreleased"):
            self.assertEqual(self.post(self.adopter, data={"theme_id": slug}).status_code, 404)
        self.assertEqual(self.post(self.adopter, platform="android").status_code, 404)
        self.assertEqual(self.wallet.call_count, 1)

    def test_admin_only_approval_and_no_self_approval(self):
        self.assertEqual(self.post(None, ACCEPT, {}).status_code, 401)
        self.assertEqual(self.post(None).status_code, 401)
        self.assertEqual(self.post(self.adopter, ACCEPT, {}).status_code, 403)
        self.creator.is_superuser = True
        self.assertEqual(self.post(self.creator, ACCEPT, {}).status_code, 403)
        self.admin_device.return_value = False
        self.assertEqual(self.post(self.reviewer, ACCEPT, {}).status_code, 403)
        self.audit.assert_not_called()
        self.wallet.assert_not_called()

    def test_no_caller_control_of_actor_recipient_amount_or_key(self):
        for field in ("creator", "adopter", "points", "idempotency_key", "platform", "shipped"):
            self.assertEqual(self.post(self.adopter, data={**SELECTION, field: 100}).status_code, 400)
            self.assertEqual(self.post(self.reviewer, ACCEPT, {field: 100}).status_code, 400)
        for invalid in ({"theme_id": 1}, {"theme_id": "Paper Moon"}, {}, []):
            self.assertEqual(self.post(self.adopter, data=invalid).status_code, 400)
        self.wallet.assert_not_called()

    def test_unverified_installation_suspension_ban_and_inactive_creator(self):
        self.accept()
        self.device.return_value = False
        self.assertEqual(self.post(self.adopter).status_code, 403)
        session = self.login.return_value
        self.device.assert_called_with(self.adopter, session.public_key, session.installation_id)
        self.device.return_value = True
        self.access.return_value = False
        self.assertEqual(self.post(self.adopter).status_code, 403)
        self.access.return_value = True
        self.banned.return_value = True
        self.assertEqual(self.post(self.adopter).status_code, 403)
        self.banned.return_value = False
        self.creator.is_active = False
        self.assertEqual(self.post(self.adopter).status_code, 404)
        self.adopter.email_verified_at = None
        self.assertEqual(self.post(self.adopter).status_code, 403)
        self.assertEqual(self.wallet.call_count, 1)

    def test_rerelease_and_new_rates_preserve_old_receipts(self):
        self.accept()
        self.assertEqual(self.post(self.adopter).status_code, 200)
        changed = replace(self.release, adoption_points=2, acceptance_points=15, chat_commit="a" * 40)
        with patch.object(registry, "SHIPPED_THEMES", (changed,)):
            self.assertFalse(self.post(self.reviewer, ACCEPT, {}).data["awarded"])
            self.assertEqual(self.post(self.adopter).data, {"recorded": True})
            self.assertEqual(self.post(self.users[3]).data, {"recorded": True})
        self.assertEqual([row.delta for row in self.credits.values()], [12, 1, 2])
        transferred = replace(changed, creator_profile_id=self.users[3].community_chat_profile_id)
        with patch.object(registry, "SHIPPED_THEMES", (transferred,)):
            self.assertEqual(self.post(self.adopter).status_code, 409)
            self.assertEqual(self.post(self.reviewer, ACCEPT, {}).status_code, 409)
        self.assertEqual(self.wallet.call_count, 3)

    def test_a_conflicting_ledger_row_cannot_approve_or_trigger_a_payment(self):
        self.accept()
        approval = next(iter(self.credits.values()))
        for field, invalid in (
            ("reference_type", "TASK"), ("reference_id", "other-theme"), ("kind", "SPEND"),
            ("delta_microroo", 0), ("created_by_slack_id", "other-issuer"),
        ):
            with self.subTest(field=field), patch.object(approval, field, invalid):
                self.assertEqual(self.post(self.adopter).status_code, 409)
                self.assertEqual(self.post(self.reviewer, ACCEPT, {}).status_code, 409)
        self.assertEqual(self.wallet.call_count, 1)
        self.audit.assert_called_once()

    def test_distinct_theme_can_pay_same_creator_for_same_member(self):
        second = replace(self.release, theme_id="night-dream")
        with patch.object(registry, "SHIPPED_THEMES", (self.release, second)):
            self.accept()
            self.assertEqual(self.post(self.adopter).status_code, 200)
            self.assertEqual(self.post(self.reviewer, ACCEPT.replace("paper-moon", "night-dream"), {}).status_code, 200)
            self.assertEqual(self.post(self.adopter, data={"theme_id": "night-dream"}).status_code, 200)
        self.assertEqual([row.delta for row in self.credits.values()], [12, 1, 12, 1])

    def test_invalid_registry_entries_are_rejected(self):
        for change in (
            {"theme_id": "relaxed"}, {"theme_id": "mlai"}, {"theme_id": "kindness"},
            {"theme_id": "x" * 49}, {"theme_id": "a--b"}, {"community": ""},
            {"creator_profile_id": UUID(int=0)}, {"chat_commit": "draft"},
            {"platforms": frozenset()}, {"platforms": frozenset({"unknown"})},
            {"adoption_points": True}, {"acceptance_points": -1},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(self.release, **change)

    def test_member_budget_is_per_account_across_installations(self):
        self.accept()
        for _ in range(12):
            self.assertEqual(self.post(self.adopter).status_code, 200)
        self.assertEqual(self.post(self.adopter).status_code, 429)
        self.assertEqual(self.post(self.users[3]).status_code, 200)
        self.assertEqual(self.wallet.call_count, 3)
