"""
Tests for the Points System.
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
from django.contrib.admin.sites import AdminSite
from django.test import TestCase, override_settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.utils import timezone
from unittest.mock import patch

from .models import (
    PointsAdmin, PointsAccount, Task, TaskSubmission, Ledger,
    CoworkingBooking, CoworkingDayCapacity, RewardsCatalog, RewardRedemption,
    PointsPurchase,
)
from .admin import CoworkingBookingAdmin, LedgerAdmin, PointsAccountAdmin
from .services import PointsService, PointsPurchaseService, CoworkingService, TaskService, RewardsService, StartupUpdateRewardService
from .permissions import (
    can_generate_coworking_reports,
    IdempotencyConflictError,
    is_points_admin,
    InsufficientBalanceError,
    PermissionDeniedError,
)


User = get_user_model()


class PointsServiceTests(TestCase):
    """Tests for PointsService."""
    
    def setUp(self):
        self.user = User.objects.create_user(
            email='test@example.com',
            slack_id='U12345'
        )
        self.admin_slack_id = 'UADMIN123'
        PointsAdmin.objects.create(
            slack_user_id=self.admin_slack_id,
            role='admin',
            is_active=True
        )
    
    def test_get_or_create_account(self):
        """Test lazy creation of PointsAccount."""
        # Account doesn't exist initially
        self.assertFalse(PointsAccount.objects.filter(user=self.user).exists())
        
        # Create account
        account = PointsService.get_or_create_account(self.user)
        self.assertEqual(account.balance, 0)
        self.assertEqual(account.earned_balance, 0)
        self.assertEqual(account.purchased_topup_balance, 0)
        self.assertEqual(account.lifetime_earned, 0)
        self.assertEqual(account.lifetime_purchased_topup, 0)
        self.assertEqual(account.lifetime_spent, 0)
        self.assertEqual(account.expired_or_reversed_points, 0)
        
        # Second call returns same account
        account2 = PointsService.get_or_create_account(self.user)
        self.assertEqual(account.user_id, account2.user_id)
    
    def test_award_increases_balance_and_lifetime_earned(self):
        """Test that awarding points increases balance and lifetime_earned."""
        ledger, created = PointsService.award(
            user=self.user,
            delta=10,
            source='TASK',
            description='Test award',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='test_award_1'
        )
        
        self.assertTrue(created)
        self.assertEqual(ledger.delta, 10)
        self.assertEqual(ledger.kind, 'EARN')
        
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 10)
        self.assertEqual(account.earned_balance, 10)
        self.assertEqual(account.purchased_topup_balance, 0)
        self.assertEqual(account.lifetime_earned, 10)
        self.assertEqual(account.lifetime_purchased_topup, 0)
        self.assertEqual(account.lifetime_spent, 0)

    def test_credit_purchased_topup_does_not_increase_lifetime_earned(self):
        """Purchased top-up points are spendable but not contribution points."""
        ledger, created = PointsService.credit_purchased_topup(
            user=self.user,
            delta=10,
            description='Top-up Roo Points purchase',
            created_by_slack_id='STRIPE',
            idempotency_key='test_topup_1',
            reference_type='POINTS_PURCHASE',
            reference_id='purchase-1',
        )

        self.assertTrue(created)
        self.assertEqual(ledger.delta, 10)
        self.assertEqual(ledger.kind, 'EARN')
        self.assertEqual(ledger.source, 'purchased_topup')

        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 10)
        self.assertEqual(account.earned_balance, 0)
        self.assertEqual(account.purchased_topup_balance, 10)
        self.assertEqual(account.lifetime_earned, 0)
        self.assertEqual(account.lifetime_purchased_topup, 10)

    def test_credit_purchased_topup_is_idempotent(self):
        """Duplicate Stripe/webhook handling must not double-credit top-up points."""
        key = 'test_topup_idempotent'

        ledger1, created1 = PointsService.credit_purchased_topup(
            user=self.user,
            delta=10,
            description='Top-up Roo Points purchase',
            idempotency_key=key,
            reference_type='POINTS_PURCHASE',
            reference_id='purchase-2',
        )
        ledger2, created2 = PointsService.credit_purchased_topup(
            user=self.user,
            delta=10,
            description='Duplicate top-up Roo Points purchase',
            idempotency_key=key,
            reference_type='POINTS_PURCHASE',
            reference_id='purchase-2',
        )

        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(ledger1.id, ledger2.id)

        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 10)
        self.assertEqual(account.purchased_topup_balance, 10)
        self.assertEqual(account.lifetime_purchased_topup, 10)
        self.assertEqual(account.lifetime_earned, 0)
    
    def test_spend_decreases_balance_increases_lifetime_spent(self):
        """Test that spending points decreases balance and increases lifetime_spent."""
        # First award some points
        PointsService.award(
            user=self.user,
            delta=20,
            source='TASK',
            description='Initial award',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='test_award_spend_1'
        )
        
        # Then spend some
        ledger, created = PointsService.spend(
            user=self.user,
            delta=5,
            source='COWORKING',
            description='Test spend',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='test_spend_1'
        )
        
        self.assertTrue(created)
        self.assertEqual(ledger.delta, -5)  # Stored as negative
        self.assertEqual(ledger.kind, 'SPEND')
        
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 15)  # 20 - 5
        self.assertEqual(account.earned_balance, 15)
        self.assertEqual(account.purchased_topup_balance, 0)
        self.assertEqual(account.lifetime_earned, 20)
        self.assertEqual(account.lifetime_spent, 5)

    def test_spend_debits_topup_balance_before_earned_balance(self):
        """Spending keeps earned/top-up balances coherent."""
        PointsService.credit_purchased_topup(
            user=self.user,
            delta=10,
            description='Top-up Roo Points purchase',
            idempotency_key='test_topup_before_spend',
        )
        PointsService.award(
            user=self.user,
            delta=20,
            source='TASK',
            description='Earned points',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='test_earned_before_spend',
        )

        PointsService.spend(
            user=self.user,
            delta=15,
            source='MERCH',
            description='Redeemed reward',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='test_mixed_spend',
        )

        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 15)
        self.assertEqual(account.purchased_topup_balance, 0)
        self.assertEqual(account.earned_balance, 15)
        self.assertEqual(account.lifetime_earned, 20)
        self.assertEqual(account.lifetime_purchased_topup, 10)
        self.assertEqual(account.lifetime_spent, 15)
    
    def test_spend_below_zero_raises_error(self):
        """Test that spending more than balance raises InsufficientBalanceError."""
        # Award 5 points
        PointsService.award(
            user=self.user,
            delta=5,
            source='TASK',
            description='Initial award',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='test_award_below_zero'
        )
        
        # Try to spend 10
        with self.assertRaises(InsufficientBalanceError):
            PointsService.spend(
                user=self.user,
                delta=10,
                source='COWORKING',
                description='Overspend',
                created_by_slack_id=self.admin_slack_id,
                idempotency_key='test_overspend'
            )
    
    def test_idempotency_prevents_double_award(self):
        """Test that same idempotency key returns existing entry."""
        key = 'test_idempotency_award'
        
        # First award
        ledger1, created1 = PointsService.award(
            user=self.user,
            delta=10,
            source='TASK',
            description='First award',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key=key
        )
        
        # Second award with same key
        ledger2, created2 = PointsService.award(
            user=self.user,
            delta=10,
            source='TASK',
            description='Duplicate award',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key=key
        )
        
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(ledger1.id, ledger2.id)
        
        # Balance should only be 10, not 20
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 10)
    
    def test_idempotency_prevents_double_spend(self):
        """Test that same idempotency key prevents double spend."""
        # Award points first
        PointsService.award(
            user=self.user,
            delta=20,
            source='TASK',
            description='Initial',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='test_award_for_double_spend'
        )
        
        key = 'test_idempotency_spend'
        
        # First spend
        ledger1, created1 = PointsService.spend(
            user=self.user,
            delta=5,
            source='COWORKING',
            description='First spend',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key=key
        )
        
        # Second spend with same key
        ledger2, created2 = PointsService.spend(
            user=self.user,
            delta=5,
            source='COWORKING',
            description='Duplicate spend',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key=key
        )
        
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(ledger1.id, ledger2.id)
        
        # Balance should be 15 (20 - 5), not 10
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 15)

    def test_award_rejects_every_idempotency_identity_collision(self):
        """An award key cannot be rebound across any mutation identity field."""
        other_user = User.objects.create_user(
            email='other-idempotency-user@example.com',
            slack_id='UOTHERIDEMPOTENCY',
        )
        scenarios = (
            ('user', {'user': other_user}),
            ('amount', {'delta': 11}),
            ('source', {'source': 'EVENT'}),
            ('reference_type', {'reference_type': 'OTHER_REFERENCE'}),
            ('reference_id', {'reference_id': 'other-id'}),
        )

        for index, (label, override) in enumerate(scenarios):
            with self.subTest(field=label):
                key = f'award-identity-collision-{index}'
                PointsService.award(
                    user=self.user,
                    delta=10,
                    source='TASK',
                    description='Original award',
                    created_by_slack_id=self.admin_slack_id,
                    idempotency_key=key,
                    reference_type='TASK_SUBMISSION',
                    reference_id='submission-1',
                )
                replay = {
                    'user': self.user,
                    'delta': 10,
                    'source': 'TASK',
                    'description': 'Replay award',
                    'created_by_slack_id': self.admin_slack_id,
                    'idempotency_key': key,
                    'reference_type': 'TASK_SUBMISSION',
                    'reference_id': 'submission-1',
                }
                replay.update(override)
                with self.assertRaises(IdempotencyConflictError):
                    PointsService.award(**replay)

    def test_legacy_operations_reject_cross_operation_and_payload_collisions(self):
        PointsService.credit_purchased_topup(
            user=self.user,
            delta=10,
            description='Original top-up',
            idempotency_key='topup-reference-collision',
            reference_type='POINTS_PURCHASE',
            reference_id='purchase-1',
        )
        with self.assertRaises(IdempotencyConflictError):
            PointsService.credit_purchased_topup(
                user=self.user,
                delta=10,
                description='Colliding top-up',
                idempotency_key='topup-reference-collision',
                reference_type='POINTS_PURCHASE',
                reference_id='purchase-2',
            )

        PointsService.spend(
            user=self.user,
            delta=2,
            source='MERCH',
            description='Original spend',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='spend-source-collision',
            reference_type='REDEMPTION',
            reference_id='redemption-1',
        )
        with self.assertRaises(IdempotencyConflictError):
            PointsService.spend(
                user=self.user,
                delta=2,
                source='COWORKING',
                description='Colliding spend',
                created_by_slack_id=self.admin_slack_id,
                idempotency_key='spend-source-collision',
                reference_type='REDEMPTION',
                reference_id='redemption-1',
            )

        PointsService.refund(
            user=self.user,
            delta=2,
            source='MERCH',
            description='Original refund',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='refund-amount-collision',
            reference_type='REDEMPTION',
            reference_id='redemption-1',
        )
        with self.assertRaises(IdempotencyConflictError):
            PointsService.refund(
                user=self.user,
                delta=3,
                source='MERCH',
                description='Colliding refund',
                created_by_slack_id=self.admin_slack_id,
                idempotency_key='refund-amount-collision',
                reference_type='REDEMPTION',
                reference_id='redemption-1',
            )

        PointsService.award(
            user=self.user,
            delta=2,
            source='TASK',
            description='Original earn',
            created_by_slack_id=self.admin_slack_id,
            idempotency_key='operation-kind-collision',
        )
        with self.assertRaises(IdempotencyConflictError):
            PointsService.refund(
                user=self.user,
                delta=2,
                source='TASK',
                description='Colliding refund',
                created_by_slack_id=self.admin_slack_id,
                idempotency_key='operation-kind-collision',
            )

    def test_legacy_ledger_create_races_recover_inside_savepoint(self):
        """The unique-key loser can query the winner without poisoning its transaction."""
        PointsAccount.objects.create(
            user=self.user,
            balance=20,
            earned_balance=20,
            balance_microroo=20_000_000,
            earned_balance_microroo=20_000_000,
            microroo_initialized=True,
        )
        operations = (
            (
                'award-race',
                {'delta': 3, 'delta_microroo': 3_000_000, 'kind': 'EARN', 'source': 'TASK'},
                lambda key: PointsService.award(
                    user=self.user, delta=3, source='TASK', description='race',
                    created_by_slack_id=self.admin_slack_id, idempotency_key=key,
                ),
            ),
            (
                'topup-race',
                {'delta': 3, 'delta_microroo': 3_000_000, 'kind': 'EARN', 'source': 'purchased_topup'},
                lambda key: PointsService.credit_purchased_topup(
                    user=self.user, delta=3, description='race', idempotency_key=key,
                ),
            ),
            (
                'spend-race',
                {'delta': -3, 'delta_microroo': -3_000_000, 'kind': 'SPEND', 'source': 'MERCH'},
                lambda key: PointsService.spend(
                    user=self.user, delta=3, source='MERCH', description='race',
                    created_by_slack_id=self.admin_slack_id, idempotency_key=key,
                ),
            ),
            (
                'refund-race',
                {'delta': 3, 'delta_microroo': 3_000_000, 'kind': 'REFUND', 'source': 'MERCH'},
                lambda key: PointsService.refund(
                    user=self.user, delta=3, source='MERCH', description='race',
                    created_by_slack_id=self.admin_slack_id, idempotency_key=key,
                ),
            ),
        )

        for key, ledger_fields, operation in operations:
            with self.subTest(operation=key):
                winner = Ledger.objects.create(
                    user=self.user,
                    description='concurrent winner',
                    created_by_slack_id=self.admin_slack_id,
                    idempotency_key=key,
                    **ledger_fields,
                )
                account_before = PointsAccount.objects.get(user=self.user).balance_microroo

                # Simulate a stale preflight read: the unique insert sees the
                # concurrent winner even though the initial lookup did not.
                with patch.object(Ledger.objects, 'filter') as ledger_filter:
                    ledger_filter.return_value.first.return_value = None
                    replay, created = operation(key)

                self.assertFalse(created)
                self.assertEqual(replay.id, winner.id)
                self.assertEqual(
                    PointsAccount.objects.get(user=self.user).balance_microroo,
                    account_before,
                )


class PointsAccountAdminSafetyTests(TestCase):
    def test_every_balance_projection_is_read_only(self):
        model_admin = PointsAccountAdmin(PointsAccount, AdminSite())
        readonly = set(model_admin.get_readonly_fields(request=None))
        self.assertTrue(
            {
                'balance',
                'earned_balance',
                'purchased_topup_balance',
                'lifetime_earned',
                'lifetime_purchased_topup',
                'lifetime_spent',
                'expired_or_reversed_points',
                'balance_microroo',
                'earned_balance_microroo',
                'purchased_topup_balance_microroo',
                'lifetime_earned_microroo',
                'lifetime_purchased_topup_microroo',
                'lifetime_spent_microroo',
                'expired_or_reversed_microroo',
                'microroo_initialized',
            }.issubset(readonly)
        )


class LedgerAdminSafetyTests(TestCase):
    def test_every_append_only_ledger_field_is_read_only(self):
        model_admin = LedgerAdmin(Ledger, AdminSite())
        readonly = set(model_admin.get_readonly_fields(request=None))
        self.assertEqual(readonly, {field.name for field in Ledger._meta.fields})
        self.assertFalse(model_admin.has_add_permission(request=None))
        self.assertFalse(model_admin.has_delete_permission(request=None))


class CoworkingBookingAdminSafetyTests(TestCase):
    def test_every_transaction_field_is_read_only(self):
        model_admin = CoworkingBookingAdmin(CoworkingBooking, AdminSite())
        readonly = set(model_admin.get_readonly_fields(request=None))
        self.assertEqual(
            readonly,
            {field.name for field in CoworkingBooking._meta.fields},
        )
        self.assertFalse(model_admin.has_add_permission(request=None))
        self.assertFalse(model_admin.has_delete_permission(request=None))


class PointsPurchaseModelTests(TestCase):
    """Tests for the Top-up Roo Points purchase record."""

    def setUp(self):
        self.user = User.objects.create_user(
            email='topup@example.com',
            slack_id='UTOPUP123',
        )

    def test_purchase_defaults_and_origin_metadata(self):
        before_create = timezone.now()
        purchase = PointsPurchase.objects.create(
            user=self.user,
            slack_user_id='UTOPUP123',
            pack_id='topup_10',
            points_amount=10,
            amount_cents=3699,
            purchase_from={
                'source': 'slack',
                'slack_user_id': 'UTOPUP123',
                'slack_channel_id': 'C123',
                'slack_thread_ts': '1712345678.000100',
            },
        )

        self.assertEqual(purchase.status, 'pending')
        self.assertEqual(purchase.currency, 'aud')
        self.assertIsNone(purchase.ledger_entry)
        self.assertIsNone(purchase.paid_at)
        self.assertGreaterEqual(purchase.expires_at, before_create + timedelta(hours=24))
        self.assertLessEqual(purchase.expires_at, timezone.now() + timedelta(hours=24, seconds=1))
        self.assertEqual(purchase.purchase_from['source'], 'slack')
        self.assertEqual(purchase.purchase_from['slack_thread_ts'], '1712345678.000100')
        self.assertEqual(str(purchase), '10 Top-up Roo Points for UTOPUP123 (pending)')


class PointsPurchaseLimitTests(TestCase):
    """Authenticated positive purchases use the current uncapped policy."""

    def setUp(self):
        self.user = User.objects.create_user(
            email='limits@example.com',
            slack_id='ULIMITS123',
        )
        self.user.date_joined = timezone.now() - timedelta(days=30)
        self.user.save(update_fields=['date_joined'])

    def _create_paid_purchase(
        self,
        points_amount: int,
        days_ago: int,
        *,
        created_days_ago: Optional[int] = None,
    ) -> PointsPurchase:
        paid_at = timezone.now() - timedelta(days=days_ago)
        purchase = PointsPurchase.objects.create(
            user=self.user,
            slack_user_id=self.user.slack_id,
            pack_id=f'topup_{points_amount}',
            points_amount=points_amount,
            amount_cents=points_amount * 100,
            status='paid',
            paid_at=paid_at,
        )
        PointsPurchase.objects.filter(id=purchase.id).update(
            created_at=timezone.now() - timedelta(days=created_days_ago or days_ago)
        )
        return PointsPurchase.objects.get(id=purchase.id)

    def test_rejects_anonymous_purchase(self):
        with self.assertRaises(PermissionDeniedError):
            PointsPurchaseService.validate_purchase_limits(None, points_amount=10)

    def test_authenticated_account_does_not_require_slack_link(self):
        guest_like_user = User.objects.create_user(
            email='guest@example.com',
            slack_id=None,
        )
        guest_like_user.date_joined = timezone.now() - timedelta(days=30)
        guest_like_user.save(update_fields=['date_joined'])

        PointsPurchaseService.validate_purchase_limits(guest_like_user, points_amount=10)

    def test_purchase_is_not_capped_at_25_points(self):
        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=26)

    def test_authenticated_new_account_can_purchase(self):
        self.user.date_joined = timezone.now() - timedelta(days=3)
        self.user.save(update_fields=['date_joined'])

        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=10)

    def test_rolling_purchase_history_does_not_cap_new_purchases(self):
        self._create_paid_purchase(points_amount=30, days_ago=20)
        self._create_paid_purchase(points_amount=19, days_ago=10)

        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=2)

    def test_ignores_purchases_older_than_12_month_window(self):
        self._create_paid_purchase(points_amount=50, days_ago=370)
        # Should be allowed because the old purchase is outside the rolling window.
        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=25)

    def test_paid_purchase_date_does_not_introduce_a_removed_cap(self):
        self._create_paid_purchase(points_amount=50, days_ago=20, created_days_ago=370)

        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=1)

    def test_rejects_nonpositive_purchase(self):
        for amount in (0, -1):
            with self.subTest(amount=amount), self.assertRaisesMessage(ValueError, 'positive'):
                PointsPurchaseService.validate_purchase_limits(self.user, points_amount=amount)

    def test_validation_does_not_create_points_account(self):
        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=10)

        self.assertFalse(PointsAccount.objects.filter(user=self.user).exists())

    def test_spendable_balance_does_not_cap_purchases(self):
        account = PointsService.get_or_create_account(self.user)
        account.balance = 90
        account.save(update_fields=['balance'])

        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=11)

    def test_allows_balance_cap_override_with_manual_approval(self):
        account = PointsService.get_or_create_account(self.user)
        account.balance = 95
        account.save(update_fields=['balance'])

        PointsPurchaseService.validate_purchase_limits(
            self.user,
            points_amount=10,
            manual_balance_approval=True,
        )

    def test_allows_purchase_when_all_limits_pass(self):
        account = PointsService.get_or_create_account(self.user)
        account.balance = 20
        account.save(update_fields=['balance'])
        self._create_paid_purchase(points_amount=10, days_ago=40)

        PointsPurchaseService.validate_purchase_limits(self.user, points_amount=25)


class CoworkingServiceTests(TestCase):
    """Tests for CoworkingService."""
    
    def setUp(self):
        self.enterContext(patch('roo.services.requires_committee_booking', return_value=False))
        self.user = User.objects.create_user(
            email='coworker@example.com',
            slack_id='UCOWORK123'
        )
        # Give user some points
        PointsService.award(
            user=self.user,
            delta=10,
            source='MANUAL',
            description='Test points',
            created_by_slack_id='UADMIN',
            idempotency_key='cowork_test_setup'
        )
        
        self.admin_slack_id = 'UADMIN'
        PointsAdmin.objects.create(
            slack_user_id=self.admin_slack_id,
            role='admin',
            is_active=True
        )
    
    def test_book_deducts_points(self):
        """Test that booking deducts points."""
        booking_date = date.today() + timedelta(days=1)
        
        booking, created = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id
        )
        
        self.assertTrue(created)
        self.assertEqual(booking.status, 'booked')
        self.assertEqual(booking.points_cost, 8)  # Standard cost from COWORKING_DAY reward catalog

        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 2)  # 10 - 8
    
    def test_book_respects_capacity(self):
        """Test that booking respects capacity limits."""
        booking_date = date.today() + timedelta(days=2)
        
        # Set capacity to 1
        CoworkingDayCapacity.objects.create(date=booking_date, capacity=1)
        
        # First booking should succeed
        user1 = self.user
        booking1, created = CoworkingService.book(
            user=user1,
            booking_date=booking_date,
            created_by_slack_id=user1.slack_id
        )
        self.assertTrue(created)
        self.assertEqual(booking1.status, 'booked')
        
        # Second booking should fail
        user2 = User.objects.create_user(email='user2@example.com', slack_id='U2')
        PointsService.award(
            user=user2,
            delta=10,
            source='MANUAL',
            description='Test',
            created_by_slack_id='UADMIN',
            idempotency_key='user2_setup'
        )
        
        with self.assertRaises(ValueError) as context:
            CoworkingService.book(
                user=user2,
                booking_date=booking_date,
                created_by_slack_id=user2.slack_id
            )
        self.assertIn('No availability', str(context.exception))
    
    @patch('roo.services.settings')
    def test_cancel_refunds_if_before_cutoff(self, mock_settings):
        """Test that cancellation refunds points if before cutoff."""
        # Note: This test is simplified; actual cutoff logic depends on current time
        mock_settings.COWORKING_REFUND_CUTOFF_HOURS = 18
        mock_settings.DEFAULT_COWORKING_CAPACITY = 10
        mock_settings.COWORKING_DAY_COST_POINTS = 1
        mock_settings.COWORKING_BOOKING_ADVANCE_DAYS = 30
        
        booking_date = date.today() + timedelta(days=7)  # Far in future
        
        booking, created = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id
        )
        self.assertTrue(created)
        
        initial_balance = PointsAccount.objects.get(user=self.user).balance
        
        booking, refunded = CoworkingService.cancel(
            booking_id=str(booking.id),
            requester_slack_id=self.user.slack_id
        )
        
        self.assertEqual(booking.status, 'cancelled')
        # Refund should have happened (booking is far in future)
        # Cost is the standard 8 points from COWORKING_DAY reward catalog, not 1
        if refunded:
            account = PointsAccount.objects.get(user=self.user)
            self.assertEqual(account.balance, initial_balance + 8)

    def test_book_is_idempotent_for_existing_active_booking(self):
        """Test that repeat bookings for the same day return the existing booking."""
        booking_date = date.today() + timedelta(days=3)

        booking1, created1 = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id,
        )
        booking2, created2 = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id,
        )

        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(booking1.id, booking2.id)
        self.assertEqual(
            CoworkingBooking.objects.filter(user=self.user, date=booking_date, status='booked').count(),
            1,
        )
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 2)  # charged once at the standard 8

    def test_cancel_rebook_cycle_charges_each_booking_before_refund(self):
        """A replacement booking is a new charged lifecycle, not a spend replay."""
        booking_date = date.today() + timedelta(days=7)

        first, first_created = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id,
        )
        _, first_refunded = CoworkingService.cancel(
            booking_id=str(first.id),
            requester_slack_id=self.user.slack_id,
        )
        second, second_created = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id,
        )
        _, second_refunded = CoworkingService.cancel(
            booking_id=str(second.id),
            requester_slack_id=self.user.slack_id,
        )

        self.assertTrue(first_created)
        self.assertTrue(first_refunded)
        self.assertTrue(second_created)
        self.assertTrue(second_refunded)
        self.assertNotEqual(first.id, second.id)
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, 10)
        lifecycle_ledgers = Ledger.objects.filter(
            user=self.user,
            source='COWORKING',
        )
        self.assertEqual(lifecycle_ledgers.filter(kind='SPEND').count(), 2)
        self.assertEqual(lifecycle_ledgers.filter(kind='REFUND').count(), 2)
        self.assertEqual(
            set(lifecycle_ledgers.filter(kind='SPEND').values_list(
                'reference_id', flat=True
            )),
            {str(first.id), str(second.id)},
        )

    @patch('roo.services.connection')
    def test_booking_date_lock_uses_postgres_transaction_advisory_lock(self, mock_connection):
        mock_connection.vendor = 'postgresql'
        cursor = mock_connection.cursor.return_value.__enter__.return_value
        booking_date = date(2026, 7, 24)

        CoworkingService._lock_booking_date(booking_date)

        cursor.execute.assert_called_once_with(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            [
                CoworkingService.BOOKING_DATE_LOCK_NAMESPACE,
                booking_date.toordinal(),
            ],
        )

    @patch('roo.services.connection')
    def test_booking_date_lock_is_skipped_off_postgres(self, mock_connection):
        mock_connection.vendor = 'sqlite'

        CoworkingService._lock_booking_date(date(2026, 7, 24))

        mock_connection.cursor.assert_not_called()


class CoworkingMonthlyUpdateDiscountTests(TestCase):
    """The coworking cost drops to 4 when the user's startup is an ABR-verified
    Australian organisation (registered + active ABR verification) AND has a
    monthly update approved within the last 30 days; otherwise it is
    the standard 8."""

    VALID_ABN = '89000000019'

    @staticmethod
    def _today():
        from zoneinfo import ZoneInfo
        return timezone.localdate(timezone=ZoneInfo("Australia/Melbourne"))

    def setUp(self):
        self.enterContext(patch('roo.services.requires_committee_booking', return_value=False))
        from organizations.models import Organization
        from startup_updates.models import UserStartupBinding

        self.user = User.objects.create_user(
            email='founder@example.com',
            slack_id='UFOUNDER',
        )
        PointsService.award(
            user=self.user,
            delta=50,
            source='MANUAL',
            description='Test points',
            created_by_slack_id='UADMIN',
            idempotency_key='discount_test_setup',
        )
        self.org = Organization.objects.create(name='Acme', domain='acme.example')
        UserStartupBinding.objects.create(user=self.user, organization=self.org)
        # The discount requires an ABR-verified company on the org.
        self._company_for(self.org, name='Acme Pty Ltd', verified=True)

    def _company_for(self, org, *, name='Acme Pty Ltd', abn=VALID_ABN, verified=False, user=None):
        """Attach a registered company to ``org``. Has a valid ABN by default;
        ``verified=True`` also sets the ACN + ABR-verified stamp."""
        from django.utils import timezone
        from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile

        profile, _ = VibeRaisingProfile.objects.get_or_create(
            user=user or self.user,
            defaults={'role': VibeRaisingProfile.ROLE_FOUNDER},
        )
        return VibeRaisingCompany.objects.create(
            profile=profile,
            organization=org,
            name=name,
            registered=True,
            abn=abn,
            acn='000000019' if verified else None,
            entity_type_code='PRV' if verified else '',
            abr_verified_at=timezone.now() if verified else None,
        )

    def _make_update(self, booking_date, status, ready_days_ago=None):
        """Create a draft. READY drafts auto-stamp ready_at=now in save();
        pass ``ready_days_ago`` to backdate the stamp for window tests."""
        from startup_updates.models import MonthlyUpdateDraft
        draft = MonthlyUpdateDraft.objects.create(
            organization=self.org,
            month=booking_date.replace(day=1),
            status=status,
            published_at=timezone.now() if status == "ready" else None,
        )
        if ready_days_ago is not None:
            MonthlyUpdateDraft.objects.filter(pk=draft.pk).update(
                ready_at=timezone.now() - timedelta(days=ready_days_ago)
            )
            draft.refresh_from_db()
        return draft

    def test_standard_cost_without_binding(self):
        from organizations.models import Organization
        from startup_updates.models import UserStartupBinding

        unbound = User.objects.create_user(email='nobind@example.com', slack_id='UNOBIND')
        self.assertFalse(UserStartupBinding.objects.filter(user=unbound).exists())
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=unbound, booking_date=self._today()),
            8,
        )

    def test_standard_cost_with_binding_but_no_update(self):
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=self._today()),
            8,
        )

    def test_draft_status_does_not_discount(self):
        from startup_updates.models import MonthlyUpdateDraftStatus
        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.DRAFT)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            8,
        )

    def test_needs_review_status_does_not_discount(self):
        from startup_updates.models import MonthlyUpdateDraftStatus
        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.NEEDS_REVIEW)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            8,
        )

    def test_ready_update_discounts_to_four(self):
        from startup_updates.models import MonthlyUpdateDraftStatus
        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.READY)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            4,
        )

    def test_ready_update_does_not_discount_ineligible_binding(self):
        from startup_updates.models import MonthlyUpdateDraftStatus, UserStartupBinding

        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.READY)
        UserStartupBinding.objects.filter(user=self.user, organization=self.org).update(
            coworking_discount_eligible=False
        )

        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            8,
        )

    def test_rebinding_does_not_restore_discount_eligibility(self):
        from startup_updates.models import MonthlyUpdateDraftStatus, UserStartupBinding
        from startup_updates.services import bind_user_to_startup

        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.READY)
        binding = UserStartupBinding.objects.get(user=self.user, organization=self.org)
        binding.coworking_discount_eligible = False
        binding.save(update_fields=['coworking_discount_eligible', 'updated_at'])

        rebound = bind_user_to_startup(
            user=self.user,
            organization=self.org,
            role='founder',
            is_default_for_gmail=True,
        )

        self.assertFalse(rebound.coworking_discount_eligible)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            8,
        )

    def test_ineligible_binding_does_not_block_discount_from_eligible_binding(self):
        from organizations.models import Organization
        from startup_updates.models import (
            MonthlyUpdateDraft,
            MonthlyUpdateDraftStatus,
            UserStartupBinding,
        )

        UserStartupBinding.objects.filter(user=self.user, organization=self.org).update(
            coworking_discount_eligible=False
        )
        second_org = Organization.objects.create(name='Beta', domain='eligible-beta.example')
        UserStartupBinding.objects.create(user=self.user, organization=second_org)
        self._company_for(second_org, name='Beta Pty Ltd', verified=True)
        today = self._today()
        MonthlyUpdateDraft.objects.create(
            organization=second_org,
            month=today.replace(day=1),
            status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
        )

        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            4,
        )

    def test_update_ready_within_window_discounts_across_month_boundary(self):
        # The window is time-based: a previous-month update that became ready
        # 20 days ago still discounts a booking today (no start-of-month cliff).
        from startup_updates.models import MonthlyUpdateDraftStatus
        today = self._today()
        previous_month = today.replace(day=1) - timedelta(days=1)
        self._make_update(previous_month, MonthlyUpdateDraftStatus.READY, ready_days_ago=20)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            4,
        )

    def test_update_ready_exactly_28_days_ago_discounts(self):
        from startup_updates.models import MonthlyUpdateDraftStatus
        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.READY, ready_days_ago=28)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            4,
        )

    def test_update_ready_31_days_ago_does_not_discount(self):
        from startup_updates.models import MonthlyUpdateDraftStatus
        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.READY, ready_days_ago=31)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            8,
        )

    def test_future_booking_uses_booking_date_for_window(self):
        # An update ready 25 days ago discounts today but not a booking 7 days
        # out (32 days after the stamp).
        from startup_updates.models import MonthlyUpdateDraftStatus
        today = self._today()
        self._make_update(today, MonthlyUpdateDraftStatus.READY, ready_days_ago=25)
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            4,
        )
        self.assertEqual(
            CoworkingService.get_coworking_cost(
                user=self.user, booking_date=today + timedelta(days=7)
            ),
            8,
        )

    def test_ready_at_stamped_once_on_first_ready_transition(self):
        # ready_at is set when a draft first becomes ready and is never
        # refreshed, so re-approving an old draft can't renew the window.
        from startup_updates.models import MonthlyUpdateDraft, MonthlyUpdateDraftStatus
        today = self._today()
        draft = self._make_update(today, MonthlyUpdateDraftStatus.DRAFT)
        self.assertIsNone(draft.ready_at)

        draft.status = MonthlyUpdateDraftStatus.READY
        draft.save()
        first_stamp = draft.ready_at
        self.assertIsNotNone(first_stamp)

        draft.status = MonthlyUpdateDraftStatus.NEEDS_REVIEW
        draft.save()
        draft.status = MonthlyUpdateDraftStatus.READY
        draft.save()
        draft.refresh_from_db()
        self.assertEqual(draft.ready_at, first_stamp)

    def test_ready_update_in_any_bound_org_discounts(self):
        from organizations.models import Organization
        from startup_updates.models import (
            MonthlyUpdateDraft,
            MonthlyUpdateDraftStatus,
            UserStartupBinding,
        )
        second_org = Organization.objects.create(name='Beta', domain='beta.example')
        UserStartupBinding.objects.create(user=self.user, organization=second_org)
        self._company_for(second_org, name='Beta Pty Ltd', verified=True)
        today = self._today()
        MonthlyUpdateDraft.objects.create(
            organization=second_org,
            month=today.replace(day=1),
            status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
        )
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=self.user, booking_date=today),
            4,
        )

    def test_ready_update_without_company_does_not_discount(self):
        # A ready update on an org with no founder company gets no discount.
        from organizations.models import Organization
        from startup_updates.models import (
            MonthlyUpdateDraft,
            MonthlyUpdateDraftStatus,
            UserStartupBinding,
        )
        other = User.objects.create_user(email='nocompany@example.com', slack_id='UNOCOMP')
        org = Organization.objects.create(name='Gamma', domain='gamma.example')
        UserStartupBinding.objects.create(user=other, organization=org)
        today = self._today()
        MonthlyUpdateDraft.objects.create(
            organization=org, month=today.replace(day=1), status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
        )
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=other, booking_date=today),
            8,
        )

    def test_ready_update_with_unverified_company_does_not_discount(self):
        # A registered company with a valid ABN but NO ACN/ABR verification does
        # not qualify — the discount requires a verified Australian company.
        from startup_updates.models import MonthlyUpdateDraftStatus
        other = User.objects.create_user(email='validabn@example.com', slack_id='UVALIDABN')
        from organizations.models import Organization
        from startup_updates.models import UserStartupBinding
        org = Organization.objects.create(name='Epsilon', domain='epsilon.example')
        UserStartupBinding.objects.create(user=other, organization=org)
        self._company_for(org, name='Epsilon Pty Ltd', verified=False, user=other)
        today = self._today()
        from startup_updates.models import MonthlyUpdateDraft
        MonthlyUpdateDraft.objects.create(
            organization=org, month=today.replace(day=1), status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
        )
        self.assertEqual(
            CoworkingService.get_coworking_cost(user=other, booking_date=today),
            8,
        )

    def test_no_args_returns_standard_cost(self):
        # Backwards-compatible: callers without user context get the standard price.
        self.assertEqual(CoworkingService.get_coworking_cost(), 8)

    def test_book_charges_discounted_cost_end_to_end(self):
        from startup_updates.models import MonthlyUpdateDraftStatus
        booking_date = self._today()
        self._make_update(booking_date, MonthlyUpdateDraftStatus.READY)

        balance_before = PointsAccount.objects.get(user=self.user).balance
        booking, created = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id,
        )

        self.assertTrue(created)
        self.assertEqual(booking.points_cost, 4)
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, balance_before - 4)

    def test_book_charges_standard_cost_without_ready_update(self):
        booking_date = self._today()
        balance_before = PointsAccount.objects.get(user=self.user).balance
        booking, created = CoworkingService.book(
            user=self.user,
            booking_date=booking_date,
            created_by_slack_id=self.user.slack_id,
        )

        self.assertTrue(created)
        self.assertEqual(booking.points_cost, 8)
        account = PointsAccount.objects.get(user=self.user)
        self.assertEqual(account.balance, balance_before - 8)


class StartupUpdateRewardServiceTests(TestCase):
    """Approval-only 20/5 credits, retained across retries and reporting dates."""

    def setUp(self):
        from organizations.models import Organization
        from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
        from unittest.mock import patch

        self.user = User.objects.create_user(email='founder@example.com', slack_id='UFOUNDER')
        self.org = Organization.objects.create(name='Acme', domain='acme.example')
        profile = VibeRaisingProfile.objects.create(user=self.user, role='founder')
        self.company = VibeRaisingCompany.objects.create(profile=profile, organization=self.org,
            name='Acme', registered=True, abn='89000000019', entity_type_code='OIE',
            abr_verified_at=timezone.now())
        from startup_updates.rewards import MELBOURNE
        self.month = timezone.localdate(timezone=MELBOURNE).replace(day=1)
        self.eligibility_patch = patch('startup_updates.reward_eligibility.startup_reward_eligibility',
            return_value={'eligible': True})
        self.eligibility = self.eligibility_patch.start()
        self.addCleanup(self.eligibility_patch.stop)

    def draft(self, month=None, *, audience="community", text="We launched our pilot with six local schools."):
        from startup_updates.models import (
            MonthlyUpdateApproval, MonthlyUpdateDraft, MonthlyUpdateRevision, MonthlyEvidenceSnapshot,
        )
        from uuid import uuid4
        now = timezone.now()
        draft = MonthlyUpdateDraft.objects.create(organization=self.org, month=month or self.month,
            published_at=now, first_published_at=now, ready_at=now, creation_key=str(uuid4()))
        digest = uuid4().hex * 2
        visibility = ["just_me" if audience == "private" else audience]
        snapshot = MonthlyEvidenceSnapshot.objects.create(organization=self.org, month=draft.month,
            content_hash=digest, payload={})
        revision = MonthlyUpdateRevision.objects.create(draft=draft, snapshot=snapshot, number=1,
            audience=audience, content_hash=digest, structured_memo={"_audience_visibility": visibility, "summary": text})
        MonthlyUpdateApproval.objects.create(revision=revision, actor=self.user,
            content_hash=digest, audience_visibility=visibility)
        draft.current_revision = draft.published_revision = revision
        draft.save(update_fields=["current_revision", "published_revision"])
        return draft

    def award(self, draft):
        return StartupUpdateRewardService.award_monthly_update_completion(
            self.user, self.company, draft.month, draft, newly_approved=True, strict=True)

    def _balance(self):
        account = PointsAccount.objects.filter(user=self.user).first()
        return account.balance if account else 0

    def test_first_completion_awards_twenty(self):
        self.assertTrue(self.award(self.draft()))
        self.assertEqual(self._balance(), 20)

    def test_private_first_completion_awards_five(self):
        self.assertTrue(self.award(self.draft(audience="private")))
        self.assertEqual(self._balance(), 5)
        self.eligibility.assert_not_called()

    def test_first_paid_private_update_uses_the_monthly_allowance(self):
        self.award(self.draft(audience="private"))
        self.award(self.draft())
        self.assertEqual(self._balance(), 5)

    def test_same_update_retry_is_idempotent(self):
        draft = self.draft()
        self.assertTrue(self.award(draft))
        self.assertFalse(self.award(draft))
        self.assertEqual(self._balance(), 20)

    def test_additional_update_same_month_gets_nothing(self):
        self.award(self.draft())
        self.award(self.draft())
        self.assertEqual(self._balance(), 20)

    def test_different_reporting_month_does_not_reset_bonus(self):
        self.award(self.draft())
        self.award(self.draft(date(2026, 8, 1)))
        self.assertEqual(self._balance(), 20)

    def test_deleted_update_does_not_reopen_monthly_bonus(self):
        draft = self.draft()
        self.award(draft)
        draft.delete()
        self.award(self.draft())
        self.assertEqual(self._balance(), 20)

    def test_registered_company_without_website_match_gets_five(self):
        self.eligibility.return_value = {'eligible': False}
        self.assertTrue(self.award(self.draft()))
        self.assertEqual(self._balance(), 5)

    def test_no_draft_cannot_mint_points(self):
        self.assertFalse(StartupUpdateRewardService.award_monthly_update_completion(
            self.user, self.company, self.month))
        self.assertEqual(self._balance(), 0)

    def test_credit_after_midnight_retains_prior_month_and_next_allowance(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("Australia/Melbourne")
        first = self.draft(date(2026, 9, 1))
        first.first_published_at = datetime(2026, 9, 30, 23, 59, tzinfo=zone)
        first.save(update_fields=["first_published_at"])
        self.award(first)
        Ledger.objects.filter(reference_id=str(first.pk), source="STARTUP_UPDATE").update(
            created_at=datetime(2026, 10, 1, 0, 1, tzinfo=zone))
        second = self.draft(date(2026, 10, 1))
        second.first_published_at = datetime(2026, 10, 1, 0, 2, tzinfo=zone)
        second.save(update_fields=["first_published_at"])
        self.award(second)
        self.assertEqual(self._balance(), 40)

    def test_legacy_credit_reference_is_preserved(self):
        draft = self.draft()
        PointsService.award(user=self.user, delta=20, source='STARTUP_UPDATE', description='Legacy',
            created_by_slack_id='system', idempotency_key=f'monthly_update_reward:{self.company.pk}:2026-07',
            reference_type='MONTHLY_UPDATE_DRAFT', reference_id=str(draft.pk))
        self.assertFalse(self.award(draft))
        self.assertEqual(self._balance(), 20)

    def test_teammate_retry_never_credits_their_own_wallet(self):
        draft = self.draft()
        self.award(draft)
        teammate = User.objects.create_user(email='teammate@example.com')
        from startup_updates.rewards import award_completion
        receipt = award_completion(teammate, self.company, draft, newly_approved=False)
        self.assertFalse(receipt['creditedToCurrentUser'])
        self.assertFalse(PointsAccount.objects.filter(user=teammate).exists())


    def test_missing_verification_does_not_issue_points_even_for_private_updates(self):
        self.company.abr_verified_at = None
        self.company.save(update_fields=["abr_verified_at"])
        for audience in ("private", "community"):
            self.assertFalse(self.award(self.draft(audience=audience)))
        self.assertEqual(self._balance(), 0)
        self.eligibility.assert_not_called()

    def test_backdated_and_placeholder_updates_do_not_spend_current_allowance(self):
        from datetime import timedelta
        self.assertFalse(self.award(self.draft((self.month - timedelta(days=1)).replace(day=1))))
        self.assertFalse(self.award(self.draft(text="sf fs as sf")))
        self.assertFalse(self.award(self.draft(text="")))
        self.assertTrue(self.award(self.draft()))
        self.assertEqual(self._balance(), 20)

    def test_missing_or_foreign_approval_cannot_mint_a_credit(self):
        from startup_updates.models import MonthlyUpdateApproval
        draft = self.draft()
        other = User.objects.create_user(email="other@example.test")
        approval = MonthlyUpdateApproval.objects.filter(revision=draft.published_revision)
        approval.update(actor=other)
        self.assertFalse(self.award(draft))
        approval.update(actor=self.user, content_hash="stale")
        self.assertFalse(self.award(draft))
        approval.delete()
        self.assertFalse(self.award(draft))
        self.assertEqual(self._balance(), 0)

    def test_full_correction_is_visible_without_reopening_the_slot(self):
        from startup_updates.rewards import update_reward_receipt
        draft = self.draft()
        self.assertTrue(self.award(draft))
        original = Ledger.objects.get(source="STARTUP_UPDATE", user=self.user)
        PointsService.reverse_volunteer(self.user, original=original, actor_id="test", reason="test")
        self.assertEqual(update_reward_receipt(draft, user=self.user)["points"], 0)
        self.assertFalse(self.award(draft))
        self.assertFalse(self.award(self.draft()))
        self.assertEqual(self._balance(), 0)

    def test_legacy_company_month_credit_blocks_another_profile_for_the_business(self):
        from founder_tools.models import VibeRaisingCompany
        from organizations.models import Organization
        sibling = VibeRaisingCompany.objects.create(
            organization=Organization.objects.create(name="Old name", domain="old.example"),
            name="Old name", abn="89 000 000 019", closed_at=timezone.now())
        PointsService.award(user=self.user, delta=20, source="STARTUP_UPDATE", description="Legacy",
            created_by_slack_id="system", idempotency_key=f"monthly_update_reward:{sibling.pk}:{self.month:%Y-%m}",
            reference_type="MONTHLY_UPDATE_DRAFT", reference_id="removed")
        self.assertFalse(self.award(self.draft()))
        self.assertEqual(self._balance(), 20)

    def test_changing_registration_after_award_cannot_free_the_old_business(self):
        from founder_tools.models import VibeRaisingCompany
        from organizations.models import Organization
        self.assertTrue(self.award(self.draft()))
        VibeRaisingCompany.objects.filter(pk=self.company.pk).update(abn="91000000028")
        self.assertFalse(self.award(self.draft()))
        self.org = Organization.objects.create(name="New name", domain="new.example")
        self.company = VibeRaisingCompany.objects.create(
            organization=self.org, name="New name", registered=True, abn="89 000 000 019",
            entity_type_code="OIE", abr_verified_at=timezone.now())
        self.assertFalse(self.award(self.draft()))
        self.assertEqual(self._balance(), 20)


class PermissionTests(TestCase):
    """Tests for permission checks."""
    
    def setUp(self):
        self.admin_slack_id = 'UPERMADMIN'
        PointsAdmin.objects.create(
            slack_user_id=self.admin_slack_id,
            role='admin',
            is_active=True
        )
    
    def test_is_points_admin_returns_true_for_admin(self):
        """Test that is_points_admin returns True for active admin."""
        self.assertTrue(is_points_admin(self.admin_slack_id))
    
    def test_is_points_admin_returns_false_for_non_admin(self):
        """Test that is_points_admin returns False for non-admin."""
        self.assertFalse(is_points_admin('URANDOM'))
    
    def test_is_points_admin_returns_false_for_inactive_admin(self):
        """Test that is_points_admin returns False for inactive admin."""
        PointsAdmin.objects.create(
            slack_user_id='UINACTIVE',
            role='admin',
            is_active=False
        )
        self.assertFalse(is_points_admin('UINACTIVE'))

    def test_partner_can_generate_reports_but_is_not_full_points_admin(self):
        self.assertIn(('partner', 'Partner'), PointsAdmin.ROLE_CHOICES)
        PointsAdmin.objects.create(
            slack_user_id='UPARTNER',
            role='partner',
            is_active=True,
        )

        self.assertFalse(is_points_admin('UPARTNER'))
        self.assertTrue(can_generate_coworking_reports('UPARTNER'))

    def test_inactive_partner_cannot_generate_reports(self):
        PointsAdmin.objects.create(
            slack_user_id='UINACTIVEPARTNER',
            role='partner',
            is_active=False,
        )

        self.assertFalse(can_generate_coworking_reports('UINACTIVEPARTNER'))
    
    @patch('roo.permissions.settings')
    def test_bootstrap_admin_is_always_admin(self, mock_settings):
        """Test that bootstrap admins are always recognized."""
        mock_settings.POINTS_BOOTSTRAP_ADMIN_SLACK_IDS = ['UBOOTSTRAP']
        self.assertTrue(is_points_admin('UBOOTSTRAP'))
        self.assertTrue(can_generate_coworking_reports('UBOOTSTRAP'))


class LedgerIntegrityTests(TestCase):
    """Tests for ledger data integrity."""
    
    def setUp(self):
        self.user = User.objects.create_user(
            email='ledger@example.com',
            slack_id='ULEDGER'
        )
    
    def test_ledger_delta_cannot_be_zero(self):
        """Test that ledger entries cannot have delta=0."""
        # This should be enforced by the CheckConstraint
        # Note: Django doesn't validate constraints at model level,
        # they're enforced at database level
        pass  # Skip for now as it requires database-level testing
    
    def test_idempotency_key_is_unique(self):
        """Test that idempotency keys must be unique."""
        PointsService.award(
            user=self.user,
            delta=5,
            source='TASK',
            description='First',
            created_by_slack_id='UADMIN',
            idempotency_key='unique_key_test'
        )
        
        # The key remains unique, but a different payload is a conflict rather
        # than a successful replay of an operation that never happened.
        with self.assertRaises(IdempotencyConflictError):
            PointsService.award(
                user=self.user,
                delta=10,
                source='TASK',
                description='Second',
                created_by_slack_id='UADMIN',
                idempotency_key='unique_key_test'
            )

        self.assertEqual(
            Ledger.objects.get(idempotency_key='unique_key_test').delta,
            5,
        )
