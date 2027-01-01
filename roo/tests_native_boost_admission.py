"""Native MLAI Chat boost charges: the relay-only admission and refund API."""

from unittest import mock
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from community_chat.models import CommunityChatDevice
from community_chat.permissions import device_chat_role, verified_device_user
from core.models import User
from roo.models import Ledger, PointsAccount
from roo.native_boost import native_charge_key
from roo.permissions import InsufficientBalanceError
from roo.services import PointsService

BOOST_TOKEN = "test-boost-service-" + "b" * 32
ROLE_TOKEN = "test-role-service-" + "r" * 32
CHANNEL = "1d9af6d1-0b19-5bc1-9246-c85110cf5c8d"
EVENT = "e" * 64
KEY = "a" * 64


def give_ready_monthly_update(user, *, summary="We launched our pilot with six local schools."):
    """Bind ``user`` to a verified startup with an approved update this month."""
    from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
    from organizations.models import Organization
    from startup_updates.models import (
        MonthlyEvidenceSnapshot,
        MonthlyUpdateApproval,
        MonthlyUpdateDraft,
        MonthlyUpdateDraftStatus,
        MonthlyUpdateRevision,
        UserStartupBinding,
    )

    organization = Organization.objects.create(name="Native Boost Pty Ltd", domain="native-boost.example")
    UserStartupBinding.objects.create(user=user, organization=organization, role="founder",
                                      coworking_discount_eligible=True)
    profile = VibeRaisingProfile.objects.create(user=user, role=VibeRaisingProfile.ROLE_FOUNDER)
    VibeRaisingCompany.objects.create(
        profile=profile, organization=organization, name="Native Boost Pty Ltd", registered=True,
        abn="89000000019", acn="000000019", entity_type_code="PRV", abr_verified_at=timezone.now(),
    )
    draft = MonthlyUpdateDraft.objects.create(
        organization=organization,
        month=timezone.localdate(timezone=ZoneInfo("Australia/Melbourne")).replace(day=1),
        status=MonthlyUpdateDraftStatus.READY,
    )
    snapshot = MonthlyEvidenceSnapshot.objects.create(organization=organization, month=draft.month,
                                                      content_hash="a" * 64, payload={})
    revision = MonthlyUpdateRevision.objects.create(
        draft=draft, snapshot=snapshot, number=1, content_hash="b" * 64, audience="community",
        structured_memo={"summary": summary},
    )
    approval = MonthlyUpdateApproval.objects.create(revision=revision, actor=user,
                                                    content_hash=revision.content_hash,
                                                    audience_visibility=["community"])
    draft.current_revision = draft.published_revision = revision
    draft.published_at = draft.first_published_at = draft.ready_at = approval.approved_at
    draft.save(update_fields=["current_revision", "published_revision", "published_at",
                              "first_published_at", "ready_at"])


@override_settings(
    COMMUNITY_CHAT_BOOST_SERVICE_TOKEN=BOOST_TOKEN,
    COMMUNITY_CHAT_ROLE_SERVICE_TOKEN=ROLE_TOKEN,
    COMMUNITY_CHAT_BOOST_CHANNEL_ID=CHANNEL,
    COMMUNITY_CHAT_RELAY_URL="wss://chat.example.test",
    COMMUNITY_CHAT_VOLUNTEER_COMMUNITY="native-boost-tests",
)
class NativeBoostAdmissionAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        self.url = reverse("native-boost-post-admission")
        self.refund_url = reverse("native-boost-post-refund")
        self.user = User.objects.create_user(email="native-founder@example.com", slack_id="UNATIVE123")
        self.device = CommunityChatDevice.objects.create(user=self.user, public_key=KEY, status="verified")
        PointsService.award(user=self.user, delta=20, source="MANUAL", description="Native boost test balance",
                            created_by_slack_id="UADMIN123", idempotency_key="native_boost_test_balance")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {BOOST_TOKEN}")
        self.payload = {"event_id": EVENT, "public_key": KEY, "channel_id": CHANNEL,
                        "relay_url": "wss://chat.example.test", "dry_run": False}

    def admit(self, **changes):
        return self.client.post(self.url, {**self.payload, **changes}, format="json")

    def refund(self, reason="store_failed", **changes):
        body = {"event_id": EVENT, "public_key": KEY, "reason": reason, **changes}
        return self.client.post(self.refund_url, body, format="json")

    def balance(self):
        return PointsAccount.objects.get(user=self.user).balance

    def charges(self):
        return Ledger.objects.filter(reference_type="BOOST_POST", kind="SPEND")

    @override_settings(COMMUNITY_CHAT_BOOST_VERIFICATION_ENABLED=True)
    def test_committed_unchecked_root_recovers_once_or_queues_removal(self):
        from integrations.models import CommunityBridgeChannel
        from roo.models import BoostModerationWork

        CommunityBridgeChannel.objects.create(
            slack_workspace_id="T05N9C1QSJC", slack_channel_id="C09BQAWJ66R",
            destination_platform="buzz", destination_channel_id=CHANNEL,
            slack_visibility="public", audience="community", enabled=True,
        )
        url = reverse("native-boost-verification")
        body = {
            **self.payload, "kind": 9, "sequence": 11, "epoch": "406d7c68-db38-4f2f-8038-e2d73a16d03b",
            "recap": False, "deleted": False, "first_seen": True, "agent": False,
        }
        first = self.client.post(url, body, format="json")
        self.assertEqual(first.data["status"], "recovered_paid")
        again = self.client.post(url, body, format="json")
        self.assertEqual(again.data["status"], "recovered_paid")
        self.assertEqual(self.charges().count(), 1)
        self.assertEqual(self.balance(), 12)
        self.assertEqual(BoostModerationWork.objects.filter(kind="alert").count(), 1)

        PointsAccount.objects.filter(user=self.user).update(
            balance=0, earned_balance=0, balance_microroo=0, earned_balance_microroo=0,
        )
        unpaid = {**body, "event_id": "b" * 64, "sequence": 12}
        self.assertEqual(self.client.post(url, unpaid, format="json").data["status"], "removal_pending")
        self.assertEqual(self.charges().count(), 1)
        deleted = {**unpaid, "deleted": True, "sequence": 13}
        self.assertEqual(self.client.post(url, deleted, format="json").data["status"], "slack_removal_pending")
        self.assertEqual(self.charges().count(), 1)

    def test_urls_keep_the_trailing_slash(self):
        self.assertEqual(self.url, "/api/v1/points/boost-posts/native-admissions/")
        self.assertEqual(self.refund_url, "/api/v1/points/boost-posts/native-admissions/refund/")

    def test_requires_the_boost_token_and_refuses_the_role_token(self):
        self.client.credentials()
        self.assertIn(self.admit().status_code, (401, 403))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {ROLE_TOKEN}")
        self.assertIn(self.admit().status_code, (401, 403))
        self.assertIn(self.refund().status_code, (401, 403))
        with override_settings(COMMUNITY_CHAT_BOOST_SERVICE_TOKEN=ROLE_TOKEN):
            self.assertIn(self.admit().status_code, (401, 403))
        with override_settings(COMMUNITY_CHAT_BOOST_SERVICE_TOKEN="short"):
            self.client.credentials(HTTP_AUTHORIZATION="Bearer short")
            self.assertIn(self.admit().status_code, (401, 403))
        self.assertFalse(self.charges().exists())

    def test_boost_checks_and_spends_the_same_combined_points(self):
        PointsAccount.objects.filter(user=self.user).update(
            balance=1, earned_balance=1, balance_microroo=1_000_000, earned_balance_microroo=1_000_000,
            digital_balance_microroo=7_500_000,
        )
        first = self.admit()
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual((first.data["balance_before"], first.data["new_balance"]), (8, 0))
        self.assertEqual(self.admit().data["new_balance"], 0)
        self.assertEqual(PointsService.get_available_microroo(self.user), 500_000)
        self.refund()
        self.assertEqual(PointsService.get_available_microroo(self.user), 8_500_000)

    def test_charges_eight_once_across_retried_publishes(self):
        first = self.admit()
        second = self.admit()
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(first.data["status"], "approved")
        self.assertEqual(first.data["charged_points"], 8)
        self.assertEqual(first.data["base_cost_points"], 8)
        self.assertEqual(first.data["discount_cost_points"], 4)
        self.assertFalse(first.data["discount_applied"])
        self.assertEqual(first.data["balance_before"], 20)
        self.assertEqual(first.data["new_balance"], 12)
        self.assertFalse(first.data["idempotent_replay"])
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertTrue(second.data["idempotent_replay"])
        self.assertEqual(second.data["ledger_entry_id"], first.data["ledger_entry_id"])
        charge = self.charges().get()
        self.assertEqual(charge.idempotency_key, native_charge_key(EVENT))
        self.assertEqual(charge.idempotency_key, f"boost_post:native:native-boost-tests:{EVENT}")
        self.assertEqual(charge.reference_id, f"native:{EVENT}")
        self.assertEqual(charge.source, "TOOLS")
        self.assertEqual(charge.created_by_slack_id, "MLAI_CHAT")
        self.assertEqual(self.balance(), 12)

    def test_admins_pay_too(self):
        from community_chat.models import ChatRole
        ChatRole.objects.create(user=self.user, role="owner")
        self.assertEqual(self.admit().data["charged_points"], 8)

    def test_blank_monthly_update_does_not_discount_a_boost(self):
        give_ready_monthly_update(self.user, summary="")
        response = self.admit()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["charged_points"], 8)
        self.assertFalse(response.data["discount_applied"])
        self.assertEqual(self.balance(), 12)

    def test_ready_monthly_update_halves_the_price(self):
        give_ready_monthly_update(self.user)
        response = self.admit()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["charged_points"], 4)
        self.assertTrue(response.data["discount_applied"])
        self.assertEqual(self.balance(), 16)

    def test_insufficient_points_is_402_with_the_slack_message_and_no_ledger(self):
        PointsAccount.objects.filter(user=self.user).update(
            balance=3, earned_balance=3, balance_microroo=3_000_000, earned_balance_microroo=3_000_000,
        )
        response = self.admit()
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(response.data["status"], "insufficient_points")
        self.assertEqual(response.data["code"], "insufficient_points")
        self.assertEqual(response.data["charged_points"], 8)
        self.assertEqual(response.data["balance_before"], 3)
        self.assertEqual(response.data["new_balance"], 3)
        self.assertFalse(response.data["discount_applied"])
        self.assertEqual(response.data["message"], "Insufficient Roo Points: 3 available, 8 required")
        self.assertFalse(self.charges().exists())

    def test_reservation_refusal_after_the_balance_check_is_402_not_500(self):
        with mock.patch("roo.services.PointsService.spend",
                        side_effect=InsufficientBalanceError("reserved")):
            response = self.admit()
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(response.data["code"], "insufficient_points")
        self.assertFalse(self.charges().exists())

    def test_unverified_revoked_or_unknown_devices_are_unlinked(self):
        self.device.status = "pending"
        self.device.save(update_fields=["status"])
        self.assertEqual(self.admit().status_code, status.HTTP_404_NOT_FOUND)
        self.device.status = "verified"
        self.device.revoked_at = timezone.now()
        self.device.save(update_fields=["status", "revoked_at"])
        response = self.admit()
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data["code"], "member_unlinked")
        self.assertEqual(self.admit(public_key="c" * 64).status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(self.charges().exists())

    def test_invalid_requests_are_400(self):
        for changes in ({"channel_id": "922c3b22-8002-4c3c-a37b-ce406a5e606e"}, {"event_id": "E" * 64},
                        {"public_key": "short"}, {"dry_run": "true"}, {"relay_url": "wss://other.example"},
                        {"relay_url": 7}):
            with self.subTest(changes=changes):
                response = self.admit(**changes)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data["code"], "invalid_post")
        self.assertEqual(self.admit(channel_id="nope").data["message"], "channel_id is not the boost channel")
        self.assertEqual(self.refund(reason="because").status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.charges().exists())

    def test_relay_url_is_compared_by_host_only(self):
        for relay_url in ("wss://chat.example.test/", "WSS://Chat.Example.Test", "wss://chat.example.test/x"):
            with self.subTest(relay_url=relay_url):
                response = self.admit(relay_url=relay_url, dry_run=True)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["status"], "approved")

    def test_dry_run_returns_the_decision_and_writes_nothing(self):
        response = self.admit(dry_run=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "approved")
        self.assertTrue(response.data["dry_run"])
        self.assertEqual(response.data["new_balance"], 12)
        self.assertIsNone(response.data["ledger_entry_id"])
        PointsAccount.objects.filter(user=self.user).update(
            balance=3, earned_balance=3, balance_microroo=3_000_000, earned_balance_microroo=3_000_000,
        )
        refused = self.admit(dry_run=True)
        self.assertEqual(refused.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertTrue(refused.data["dry_run"])
        self.assertFalse(self.charges().exists())
        self.assertFalse(Ledger.objects.filter(reference_id=f"native:{EVENT}").exists())

    def test_refund_restores_the_balance_once(self):
        self.admit()
        first = self.refund()
        second = self.refund()
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(first.data["status"], "refunded")
        self.assertEqual(second.data["status"], "already_refunded")
        self.assertEqual(self.balance(), 20)
        self.assertEqual(Ledger.objects.filter(kind="REFUND", reference_id=f"native:{EVENT}").count(), 1)
        replay = self.admit()
        self.assertEqual(replay.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(replay.data["status"], "refunded")
        self.assertEqual(self.balance(), 20)

    def test_refund_without_a_charge_tombstones_a_later_admission(self):
        response = self.refund(reason="charge_uncertain")
        self.assertEqual(response.data["status"], "no_charge")
        late = self.admit()
        self.assertEqual(late.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(late.data["status"], "voided")
        self.assertFalse(self.charges().exists())
        self.assertEqual(self.balance(), 20)

    def test_refund_locks_the_member_before_looking_for_the_charge(self):
        calls = []
        original = User.objects.select_for_update

        def record(*args, **kwargs):
            calls.append("lock")
            return original(*args, **kwargs)

        lookups = []
        original_filter = Ledger.objects.filter

        def watch(*args, **kwargs):
            if kwargs.get("idempotency_key") == native_charge_key(EVENT):
                lookups.append(len(calls))
            return original_filter(*args, **kwargs)

        with mock.patch.object(User.objects, "select_for_update", side_effect=record), \
                mock.patch.object(Ledger.objects, "filter", side_effect=watch):
            self.assertEqual(self.refund().data["status"], "no_charge")
        # The decisive lookup (the last one) runs only after the member lock.
        self.assertEqual(calls, ["lock"])
        self.assertGreaterEqual(lookups[-1], 1)

    def test_refund_after_unlink_still_locks_the_former_device_owner(self):
        from roo.native_boost import _refund_lock_candidates
        self.device.status = "revoked"
        self.device.revoked_at = timezone.now()
        self.device.save(update_fields=["status", "revoked_at"])
        self.assertIsNone(verified_device_user(KEY))
        self.assertEqual(_refund_lock_candidates(native_charge_key(EVENT), KEY), [self.user.pk])
        self.assertEqual(_refund_lock_candidates(native_charge_key(EVENT), "f" * 64), [])
        self.assertEqual(self.refund().data["status"], "no_charge")

    def test_admission_tombstoned_while_charging_is_rolled_back(self):
        from roo.native_boost import _void_cache_key
        from roo.services import PointsService as Points
        real_spend = Points.spend

        def spend_then_tombstone(*args, **kwargs):
            result = real_spend(*args, **kwargs)
            cache.add(_void_cache_key(EVENT), 1, 60)
            return result

        with mock.patch("roo.services.PointsService.spend", side_effect=spend_then_tombstone):
            response = self.admit()
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["status"], "voided")
        self.assertFalse(self.charges().exists())
        self.assertEqual(self.balance(), 20)

    def test_event_bound_to_another_member_is_a_conflict(self):
        self.admit()
        other = User.objects.create_user(email="other-native@example.com")
        CommunityChatDevice.objects.create(user=other, public_key="d" * 64, status="verified")
        response = self.admit(public_key="d" * 64)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["code"], "idempotency_conflict")
        self.assertEqual(self.charges().count(), 1)

    def test_verified_device_user_and_device_role(self):
        self.assertEqual(verified_device_user(KEY), self.user)
        self.assertEqual(device_chat_role(KEY), "member")
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertIsNone(verified_device_user(KEY))
        self.assertEqual(device_chat_role(KEY), "member")
        self.assertIsNone(verified_device_user("f" * 64))

    @override_settings(COMMUNITY_CHAT_BOOST_RECAPS_ENABLED=True, COMMUNITY_CHAT_VOLUNTEER_ENABLED=True)
    def test_native_recap_requires_review_and_awards_once_after_publication(self):
        from community_chat.volunteer.models import VolunteerRecognition, VolunteerSourceReceipt
        from community_chat.volunteer.services import decision
        from roo.native_boost import native_boost_route
        from roo.native_boost_recaps import ACTION, confirm_recap_publication

        text = "Event recap: My photos from an MLAI meetup https://social.example/recap"
        self.assertEqual(self.admit(recap_text=text, dry_run=True).data["status"], "recap_pending")
        self.assertFalse(VolunteerRecognition.objects.filter(action_key=ACTION).exists())
        self.assertEqual(self.admit(recap_text=text).data["status"], "recap_pending")
        self.assertEqual(self.admit(recap_text=text).data["status"], "recap_pending")
        self.assertEqual(self.balance(), 20)
        record = VolunteerRecognition.objects.get(action_key=ACTION, user=self.user)
        reviewer = User.objects.create_user(email="reviewer@example.com", is_superuser=True)
        decision(record, reviewer, {
            "decision": "approve", "version": record.version,
            "note": "Verified the recent MLAI event and member's social post.",
        })
        self.assertEqual(self.admit(recap_text=text, dry_run=True).data["status"], "recap_approved")
        self.assertFalse(VolunteerSourceReceipt.objects.filter(recognition=record).exists())
        self.assertEqual(self.admit(recap_text=text).data["status"], "recap_approved")
        self.assertEqual(self.admit(recap_text=text).data["status"], "recap_approved")
        self.assertEqual(self.admit(recap_text=text, event_id="f" * 64).data["status"], "recap_used")
        self.assertEqual(native_boost_route(EVENT), "recap")
        self.assertFalse(self.charges().exists())
        self.assertEqual(self.balance(), 20)

        callback = {"event_id": EVENT, "channel_id": CHANNEL, "public_key": KEY, "content": text}
        confirm_recap_publication(**{**callback, "content": "different content"})
        self.assertEqual(self.balance(), 20)
        confirm_recap_publication(**callback)
        confirm_recap_publication(**callback)
        self.assertEqual(self.balance(), 26)
        record.refresh_from_db()
        self.assertEqual(record.ledger.delta, 6)

    @override_settings(COMMUNITY_CHAT_BOOST_RECAPS_ENABLED=True, COMMUNITY_CHAT_VOLUNTEER_ENABLED=True)
    def test_failed_store_releases_the_approved_recap_for_a_fresh_event(self):
        from community_chat.volunteer.models import VolunteerRecognition
        from roo.native_boost_recaps import ACTION

        text = "Event recap: My photos from an MLAI meetup https://social.example/recap"
        self.assertEqual(self.admit(recap_text=text).data["status"], "recap_pending")
        VolunteerRecognition.objects.filter(action_key=ACTION, user=self.user).update(status="approved")
        self.assertEqual(self.admit(recap_text=text).data["status"], "recap_approved")
        self.assertEqual(self.refund().data["status"], "refunded")
        self.assertEqual(self.admit(recap_text=text).data["status"], "refunded")
        self.assertEqual(self.admit(recap_text=text, event_id="f" * 64).data["status"], "recap_approved")
        self.assertEqual(self.balance(), 20)
