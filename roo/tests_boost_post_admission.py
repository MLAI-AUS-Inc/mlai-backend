from datetime import timedelta
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from core.models import User
from integrations.models import CommunityBridgeChannel, CommunityBridgeDelivery
from roo.models import BoostPostAdmission, Ledger, PointsAccount
from roo.services import PointsService


@override_settings(ROO_API_KEY='test-roo-key')
class BoostPostAdmissionAPITests(APITestCase):
    def setUp(self):
        self.url = reverse('boost-post-admission')
        self.user = User.objects.create_user(
            email='boost-founder@example.com',
            slack_id='UFOUNDER123',
        )
        PointsService.award(
            user=self.user,
            delta=20,
            source='MANUAL',
            description='Boost admission test balance',
            created_by_slack_id='UADMIN123',
            idempotency_key='boost_admission_test_balance',
        )
        self.client.credentials(HTTP_X_API_KEY='test-roo-key')
        self.payload = {
            'submission_key': 'boost-post:TTEAM123:CBOOST123:1796170000.000100',
            'workspace_id': 'TTEAM123',
            'channel_id': 'CBOOST123',
            'root_message_ts': '1796170000.000100',
            'poster_slack_id': 'UFOUNDER123',
            'root_text': 'Please boost https://www.linkedin.com/posts/example-123',
            'social_post_url': 'https://www.linkedin.com/posts/example-123',
        }

    def test_requires_strict_roo_api_key(self):
        self.client.credentials()
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_standard_post_costs_eight_points_and_is_idempotent(self):
        first = self.client.post(self.url, self.payload, format='json')
        second = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(first.data['status'], 'approved')
        self.assertEqual(first.data['base_cost_points'], 8)
        self.assertEqual(first.data['charged_points'], 8)
        self.assertFalse(first.data['discount_applied'])
        self.assertEqual(first.data['new_balance'], 12)
        self.assertFalse(first.data['idempotent_replay'])
        self.assertTrue(second.data['idempotent_replay'])
        self.assertEqual(
            Ledger.objects.filter(reference_type='BOOST_POST').count(),
            1,
        )
        self.assertEqual(PointsAccount.objects.get(user=self.user).balance, 12)

    def test_shared_approved_update_for_verified_australian_startup_gets_half_price(self):
        from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
        from organizations.models import Organization
        from startup_updates.models import (
            MonthlyUpdateDraft,
            MonthlyUpdateDraftStatus,
            MonthlyEvidenceSnapshot,
            MonthlyUpdateRevision,
            MonthlyUpdateApproval,
            UserStartupBinding,
        )

        organization = Organization.objects.create(
            name='Boost Pty Ltd',
            domain='boost.example',
        )
        UserStartupBinding.objects.create(user=self.user, organization=organization,
            role='founder', coworking_discount_eligible=True)
        profile = VibeRaisingProfile.objects.create(
            user=self.user,
            role=VibeRaisingProfile.ROLE_FOUNDER,
        )
        VibeRaisingCompany.objects.create(
            profile=profile,
            organization=organization,
            name='Boost Pty Ltd',
            registered=True,
            abn='89000000019',
            acn='000000019',
            entity_type_code='PRV',
            abr_verified_at=timezone.now(),
        )
        draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=timezone.localdate(timezone=ZoneInfo("Australia/Melbourne")).replace(day=1),
            status=MonthlyUpdateDraftStatus.READY,
        )
        snapshot = MonthlyEvidenceSnapshot.objects.create(organization=organization,
            month=draft.month, content_hash='a' * 64, payload={})
        revision = MonthlyUpdateRevision.objects.create(draft=draft, snapshot=snapshot,
            number=1, content_hash='b' * 64, audience='community')
        approval = MonthlyUpdateApproval.objects.create(revision=revision, actor=self.user,
            content_hash=revision.content_hash, audience_visibility=['community'])
        draft.current_revision = draft.published_revision = revision
        draft.published_at = draft.first_published_at = draft.ready_at = approval.approved_at
        draft.save(update_fields=['current_revision', 'published_revision', 'published_at', 'first_published_at', 'ready_at'])

        response = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['charged_points'], 4)
        self.assertTrue(response.data['discount_applied'])
        self.assertEqual(response.data['new_balance'], 16)

    def test_insufficient_points_rejects_without_ledger_debit(self):
        account = PointsAccount.objects.get(user=self.user)
        account.balance = 7
        account.earned_balance = 7
        account.save(update_fields=['balance', 'earned_balance'])

        response = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(response.data['code'], 'insufficient_points')
        self.assertEqual(response.data['charged_points'], 8)
        self.assertEqual(response.data['new_balance'], 7)
        self.assertFalse(Ledger.objects.filter(reference_type='BOOST_POST').exists())
        self.assertEqual(PointsAccount.objects.get(user=self.user).balance, 7)

    @override_settings(ROO_LINK_LOVE_SLACK_CHANNEL_ID="CBOOST123")
    def test_roo_confirmation_queues_one_mirror_delete_without_slack_callback(self):
        from integrations.services.community_bridge.store import ingest_slack_event

        PointsAccount.objects.filter(user=self.user).update(balance=7, earned_balance=7)
        decision = self.client.post(self.url, self.payload, format="json")
        self.assertEqual(decision.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        mapping = CommunityBridgeChannel.objects.create(
            slack_workspace_id=self.payload["workspace_id"],
            slack_channel_id=self.payload["channel_id"],
            slack_visibility="public",
            destination_platform="buzz",
            destination_channel_id="922c3b22-8002-4c3c-a37b-ce406a5e606e",
            audience="community",
        )
        removal_url = reverse("boost-post-mirror-removal", args=[decision.data["admission_id"]])
        body = {"submission_key": self.payload["submission_key"]}
        bad_key = self.client.post(removal_url, {"submission_key": "unrelated"}, format="json")
        self.assertEqual(bad_key.status_code, status.HTTP_404_NOT_FOUND)

        first = self.client.post(removal_url, body, format="json")
        self.assertEqual(first.data["status"], "enqueued")
        replay = self.client.post(removal_url, body, format="json")
        self.assertEqual(replay.data["status"], "duplicate")
        deletion = CommunityBridgeDelivery.objects.get(channel=mapping)
        self.assertEqual(deletion.delivery_type, "delete")
        self.assertEqual(deletion.source_message_id, self.payload["root_message_ts"])
        self.assertEqual(deletion.target_channel_id, mapping.destination_channel_id)
        self.assertEqual(ingest_slack_event({
            "team_id": mapping.slack_workspace_id,
            "event_id": "EvLateBoostCreate",
            "event": {
                "type": "message", "channel_type": "channel",
                "channel": mapping.slack_channel_id,
                "ts": self.payload["root_message_ts"], "user": self.user.slack_id,
                "text": "Late create after the confirmed removal",
            },
        })["reason"], "duplicate_source_message")

    def test_insufficient_admission_can_be_atomically_rechecked_after_earning_points(self):
        account = PointsAccount.objects.get(user=self.user)
        account.balance = 7
        account.earned_balance = 7
        account.save(update_fields=['balance', 'earned_balance'])
        first = self.client.post(self.url, self.payload, format='json')

        account.balance = 12
        account.earned_balance = 12
        account.save(update_fields=['balance', 'earned_balance'])
        recheck_payload = {**self.payload, 'recheck_insufficient_points': True}
        second = self.client.post(self.url, recheck_payload, format='json')
        replay = self.client.post(self.url, recheck_payload, format='json')

        self.assertEqual(first.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data['status'], 'approved')
        self.assertTrue(second.data['recheck_requested'])
        self.assertEqual(second.data['new_balance'], 4)
        self.assertEqual(replay.status_code, status.HTTP_200_OK)
        self.assertEqual(
            Ledger.objects.filter(reference_type='BOOST_POST').count(),
            1,
        )

    def test_insufficient_admission_stays_terminal_without_explicit_recheck(self):
        account = PointsAccount.objects.get(user=self.user)
        account.balance = 7
        account.earned_balance = 7
        account.save(update_fields=['balance', 'earned_balance'])
        first = self.client.post(self.url, self.payload, format='json')

        account.balance = 12
        account.earned_balance = 12
        account.save(update_fields=['balance', 'earned_balance'])
        replay = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(first.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(replay.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertFalse(Ledger.objects.filter(reference_type='BOOST_POST').exists())

    def test_recheck_flag_must_be_boolean(self):
        response = self.client.post(
            self.url,
            {**self.payload, 'recheck_insufficient_points': 'true'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['code'], 'invalid_post')

    def test_unlinked_member_is_rejected(self):
        self.payload['poster_slack_id'] = 'UUNKNOWN123'

        response = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data['code'], 'member_unlinked')
        self.assertEqual(BoostPostAdmission.objects.get().status, 'member_unlinked')

    def test_any_website_link_is_eligible(self):
        self.payload['social_post_url'] = 'https://example.com/not-a-social-post'

        response = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['status'], 'approved')
        self.assertEqual(response.data['charged_points'], 8)
        self.assertEqual(
            BoostPostAdmission.objects.get().social_post_url,
            'https://example.com/not-a-social-post',
        )

    def test_post_without_a_link_is_still_eligible(self):
        self.payload.pop('social_post_url')
        self.payload['root_text'] = 'Please help boost my startup update'

        response = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['status'], 'approved')
        self.assertEqual(response.data['charged_points'], 8)
        self.assertEqual(BoostPostAdmission.objects.get().social_post_url, '')

    def test_idempotency_key_cannot_be_rebound_to_another_member(self):
        first = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.payload['poster_slack_id'] = 'UOTHER123'

        response = self.client.post(self.url, self.payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data['code'], 'idempotency_conflict')
        self.assertEqual(Ledger.objects.filter(reference_type='BOOST_POST').count(), 1)


NATIVE_EVENT = 'f' * 64


@override_settings(ROO_API_KEY='test-roo-key', COMMUNITY_CHAT_VOLUNTEER_COMMUNITY='native-boost-tests')
class NativeOriginSlackBoostTests(APITestCase):
    """A Slack copy of a charged native Chat post is never charged again."""

    def setUp(self):
        self.url = reverse('boost-post-admission')
        self.user = User.objects.create_user(email='mirror-founder@example.com', slack_id='UMIRROR123')
        PointsService.award(user=self.user, delta=20, source='MANUAL', description='Mirror test balance',
                            created_by_slack_id='UADMIN123', idempotency_key='boost_mirror_test_balance')
        self.client.credentials(HTTP_X_API_KEY='test-roo-key')
        self.payload = {
            'submission_key': 'boost-post:TTEAM123:CBOOST123:1796170000.000200',
            'workspace_id': 'TTEAM123',
            'channel_id': 'CBOOST123',
            'root_message_ts': '1796170000.000200',
            'poster_slack_id': 'UMIRROR123',
            'root_text': 'Please boost my launch',
        }
        self.mapping = CommunityBridgeChannel.objects.create(
            slack_workspace_id='TTEAM123', slack_channel_id='CBOOST123', slack_visibility='public',
            destination_platform='buzz', destination_channel_id='1d9af6d1-0b19-5bc1-9246-c85110cf5c8d',
            audience='community',
        )

    def native_charge(self, delta=8):
        from roo.native_boost import native_charge_key
        ledger, _ = PointsService.spend(
            user=self.user, delta=delta, source='TOOLS',
            description='Boost My Startup post approval (MLAI Chat)', created_by_slack_id='MLAI_CHAT',
            idempotency_key=native_charge_key(NATIVE_EVENT), reference_type='BOOST_POST',
            reference_id=f'native:{NATIVE_EVENT}',
        )
        return ledger

    def link(self):
        from integrations.models import CommunityBridgeMessageLink
        return CommunityBridgeMessageLink.objects.create(
            channel=self.mapping, source_platform='buzz', source_channel_id=self.mapping.destination_channel_id,
            source_message_id=NATIVE_EVENT, destination_platform='slack', destination_channel_id='CBOOST123',
            destination_message_id=self.payload['root_message_ts'],
        )

    def pending_delivery(self):
        from integrations.services.community_bridge.public_echo import COMMUNITY_STAMP
        return CommunityBridgeDelivery.objects.create(
            channel=self.mapping, target_platform='slack', source_platform='buzz', delivery_type='create',
            source_message_id=NATIVE_EVENT, target_channel_id='CBOOST123', available_at=timezone.now(),
            payload={COMMUNITY_STAMP: {'actor': {'kind': 'member', 'slack_user_id': 'UMIRROR123',
                                                 'workspace_id': 'TTEAM123'}}},
        )

    def spends(self):
        return Ledger.objects.filter(reference_type='BOOST_POST', kind='SPEND')

    def test_linked_native_root_with_a_charge_is_approved_without_a_second_debit(self):
        ledger = self.native_charge()
        self.link()
        first = self.client.post(self.url, self.payload, format='json')
        replay = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(first.data['status'], 'approved')
        self.assertTrue(first.data['native_origin'])
        self.assertEqual(first.data['charged_points'], 8)
        self.assertEqual(first.data['ledger_entry_id'], ledger.pk)
        self.assertEqual(replay.status_code, status.HTTP_200_OK)
        self.assertTrue(replay.data['native_origin'])
        self.assertEqual(self.spends().count(), 1)
        self.assertEqual(PointsAccount.objects.get(user=self.user).balance, 12)

    def test_in_flight_native_mirror_asks_roo_to_retry_and_stores_nothing(self):
        self.native_charge()
        self.pending_delivery()
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data['code'], 'native_mirror_pending')
        self.assertEqual(response.data['retry_window_seconds'], 24 * 60 * 60 + 15 * 60)
        self.assertEqual(response['Retry-After'], '15')
        self.assertFalse(BoostPostAdmission.objects.exists())
        self.assertEqual(self.spends().count(), 1)

    def test_old_in_progress_mirror_is_still_in_flight_not_charged_again(self):
        # Age is not measured from creation: a delivery held back by retries
        # for longer than the window must not fall through to a Slack charge.
        self.native_charge()
        delivery = self.pending_delivery()
        old = timezone.now() - timedelta(minutes=40)
        for delivery_status in ('pending', 'processing', 'failed'):
            with self.subTest(status=delivery_status):
                CommunityBridgeDelivery.objects.filter(pk=delivery.pk).update(
                    status=delivery_status, created_at=old, updated_at=old)
                response = self.client.post(self.url, self.payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
                self.assertEqual(response.data['code'], 'native_mirror_pending')
        # A completed delivery counts from when it last changed.
        CommunityBridgeDelivery.objects.filter(pk=delivery.pk).update(
            status='completed', created_at=old, updated_at=timezone.now())
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.data['code'], 'native_mirror_pending')
        self.assertEqual(self.spends().count(), 1)
        self.assertFalse(BoostPostAdmission.objects.exists())

    def test_long_finished_or_stuck_mirror_no_longer_holds_slack_posts(self):
        self.native_charge()
        delivery = self.pending_delivery()
        CommunityBridgeDelivery.objects.filter(pk=delivery.pk).update(
            status='completed', updated_at=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self.client.post(self.url, self.payload, format='json').status_code,
                         status.HTTP_201_CREATED)
        BoostPostAdmission.objects.all().delete()
        CommunityBridgeDelivery.objects.filter(pk=delivery.pk).update(
            status='processing', created_at=timezone.now() - timedelta(hours=25))
        response = self.client.post(self.url, self.payload, format='json')
        self.assertNotEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def test_previously_pending_root_never_falls_through_when_delivery_ages_out(self):
        ledger = self.native_charge()
        delivery = self.pending_delivery()
        now = timezone.now()
        root_ts = f'{int(now.timestamp()) - 25 * 60 * 60}.000200'
        self.payload.update(
            root_message_ts=root_ts,
            submission_key=f'boost-post:TTEAM123:CBOOST123:{root_ts}',
            retrying_native_mirror=True,
        )
        stale = now - timedelta(hours=25, minutes=10)
        for delivery_status in ('processing', 'completed'):
            with self.subTest(status=delivery_status):
                CommunityBridgeDelivery.objects.filter(pk=delivery.pk).update(
                    status=delivery_status, created_at=stale, updated_at=stale,
                )
                response = self.client.post(self.url, self.payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
                self.assertEqual(response.data['code'], 'native_mirror_pending')
                self.assertEqual(self.spends().count(), 1)
        self.link()
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data['native_origin'])
        self.assertEqual(response.data['ledger_entry_id'], ledger.pk)
        self.assertEqual(self.spends().count(), 1)

    def test_native_mirror_without_a_charge_keeps_the_slack_charge(self):
        # Flag on or off, no native ledger means the Slack root pays as before.
        self.link()
        self.pending_delivery()
        for enabled in (False, True):
            BoostPostAdmission.objects.all().delete()
            Ledger.objects.filter(reference_type='BOOST_POST').delete()
            with self.subTest(enabled=enabled), override_settings(
                    COMMUNITY_CHAT_NATIVE_BOOST_ADMISSIONS_ENABLED=enabled):
                response = self.client.post(self.url, self.payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)
                self.assertFalse(response.data['native_origin'])
                self.assertEqual(response.data['charged_points'], 8)
                self.assertEqual(self.spends().count(), 1)

    def test_refunded_native_charge_does_not_make_the_slack_root_free(self):
        from roo.native_boost import NativeBoostPostAdmissionService
        self.native_charge()
        from community_chat.models import CommunityChatDevice
        CommunityChatDevice.objects.create(user=self.user, public_key='a' * 64, status='verified')
        NativeBoostPostAdmissionService.refund(event_id=NATIVE_EVENT, public_key='a' * 64, reason='store_failed')
        self.link()
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.data['native_origin'])
        self.assertEqual(self.spends().count(), 2)

    def test_slack_origin_root_is_unaffected_by_other_native_charges(self):
        self.native_charge()
        response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.data['native_origin'])
        self.assertEqual(response.data['charged_points'], 8)
        self.assertEqual(self.spends().count(), 2)

    def test_reservation_refusal_after_the_balance_check_is_402_not_500(self):
        from roo.permissions import InsufficientBalanceError
        from unittest import mock
        with mock.patch('roo.services.PointsService.spend', side_effect=InsufficientBalanceError('reserved')):
            response = self.client.post(self.url, self.payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(response.data['code'], 'insufficient_points')
        self.assertEqual(BoostPostAdmission.objects.get().status, 'insufficient_points')
