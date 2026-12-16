
from unittest import TestCase
from unittest.mock import patch, MagicMock
from datetime import date, datetime, timezone

from community_chat import arcade_passes
from core.models import User
from roo.coworking_calendar import LastCommitteeCancellationBlocked
from roo.services import CoworkingPriceChangedError, CoworkingService, PointsService
from roo.models import CoworkingBooking, Ledger, PointsAccount, RewardsCatalog
from roo.serializers import CoworkingBookingSerializer

class CoworkingCostTest(TestCase):
    def setUp(self):
        self.user = MagicMock()
        self.user.id = 1
        self.user.email = 'test@example.com'

    @patch('roo.models.RewardsCatalog.objects.get')
    # Use string for settings to avoid import issues if needed, but patch object is fine
    @patch('roo.services.settings') 
    def test_get_coworking_cost_with_reward(self, mock_settings, mock_get):
        # Setup mock reward
        mock_reward = MagicMock()
        mock_reward.cost_points = 10
        mock_get.return_value = mock_reward
        
        # Test
        cost = CoworkingService.get_coworking_cost()
        
        # Verify
        self.assertEqual(cost, 10)
        mock_get.assert_called_with(code='COWORKING_DAY', is_active=True)

    @patch('roo.models.RewardsCatalog.objects.get')
    @patch('roo.services.settings') 
    def test_get_coworking_cost_no_reward_fallback(self, mock_settings, mock_get):
        # Setup no reward
        mock_get.side_effect = RewardsCatalog.DoesNotExist
        
        # Set setting to explicit 4 to verify it falls back to settings
        mock_settings.COWORKING_DAY_COST_POINTS = 4
        
        # Test
        cost = CoworkingService.get_coworking_cost()
        
        # Verify
        self.assertEqual(cost, 4) 


class CoworkingArcadeTests(TestCase):
    """Exercise booking and cancellation with only the storage boundary mocked."""

    def setUp(self):
        self.user = User(pk=33, slack_id="UOWNER")
        # Pricing/pass tests use an ordinary weekday; coverage has its own suite.
        self.enterContext(patch(
            "roo.coworking_calendar.timezone.now",
            return_value=datetime(2026, 12, 21, tzinfo=timezone.utc),
        ))
        self.day = date(2026, 12, 22)
        users = self.enterContext(patch.object(User.objects, "select_for_update"))
        users.return_value.filter.return_value.first.return_value = self.user
        users.return_value.filter.return_value.order_by.return_value = [self.user]
        self.enterContext(patch.object(CoworkingService, "_lock_booking_date"))
        self.capacity = self.enterContext(
            patch.object(CoworkingService, "check_availability", return_value=(1, 1))
        )
        self.price = self.enterContext(
            patch.object(CoworkingService, "get_coworking_cost", return_value=4)
        )
        self.existing = self.enterContext(patch.object(CoworkingBooking.objects, "filter"))
        self.existing.return_value.first.return_value = None
        self.save = self.enterContext(patch.object(CoworkingBooking, "save"))
        self.spend = self.enterContext(patch.object(PointsService, "spend"))
        self.redeem = self.enterContext(patch.object(arcade_passes, "redeem", return_value=True))

    def book(self, expected=0):
        return CoworkingService.book.__wrapped__(
            self.user, self.day, self.user.slack_id, expected_points_cost=expected,
        )

    def test_quote_does_not_consume_a_pass_or_apply_it_to_a_free_day(self):
        with patch.object(arcade_passes, "available", return_value=True) as available:
            self.assertEqual(CoworkingService.quote(self.user, self.day), (0, True))
            self.price.return_value = 0
            self.assertEqual(CoworkingService.quote(self.user, self.day), (0, False))
        available.assert_called_once_with(self.user, "coworking", 4)
        self.redeem.assert_not_called()

    def test_pass_covers_a_normal_desk_without_wallet_and_replay_is_free(self):
        booking, created = self.book()
        self.assertTrue(created)
        self.assertEqual(booking.booking_source, "points")
        self.assertEqual(booking.points_cost, 0)
        self.assertEqual(booking.original_points_cost, 4)
        self.assertEqual(booking.purchased_points_cost_microroo, 0)
        self.assertIsNone(booking.ledger_entry_id)
        self.assertTrue(CoworkingBookingSerializer(booking).data["arcade_pass"])
        self.assertFalse(CoworkingService.monthly_update_discount_applied(booking))
        self.existing.return_value.first.return_value = booking
        self.assertEqual(self.book(), (booking, False))
        self.redeem.assert_called_once_with(self.user, "coworking", 4, str(booking.pk))
        self.spend.assert_not_called()
        self.save.assert_called_once_with(force_insert=True)

    def test_full_desk_and_stale_price_never_charge(self):
        self.capacity.return_value = (0, 1)
        with self.assertRaisesRegex(ValueError, "No availability"):
            self.book()
        self.redeem.assert_not_called()
        self.capacity.return_value = (1, 1)
        self.redeem.return_value = False
        with self.assertRaises(CoworkingPriceChangedError):
            self.book()
        self.spend.assert_not_called()
        self.save.assert_not_called()

    def test_regular_paid_booking_still_uses_a_wallet_debit(self):
        self.redeem.return_value = False
        ledger = Ledger(
            pk=1, delta=-4, delta_microroo=-4_000_000,
            purchased_delta_microroo=0,
        )
        self.spend.return_value = (ledger, True)
        with patch.object(PointsAccount.objects, "select_for_update") as accounts:
            accounts.return_value.filter.return_value.first.return_value = None
            booking, created = self.book(expected=4)
        self.assertTrue(created)
        self.assertFalse(booking.arcade_pass)
        self.assertEqual(booking.ledger_entry, ledger)
        self.assertEqual(booking.points_cost, 4)
        self.assertEqual(booking.purchased_points_cost_microroo, 0)
        self.spend.assert_called_once()
        self.assertEqual(self.spend.call_args.kwargs["delta"], 4)

    def test_batch_preflight_accepts_a_pass_holder_without_a_wallet(self):
        with (
            patch.object(CoworkingBooking.objects, "select_for_update") as rows,
            patch.object(PointsAccount.objects, "select_for_update") as accounts,
            patch.object(arcade_passes, "available", return_value=True),
            patch.object(CoworkingService, "book", side_effect=CoworkingService.book.__wrapped__),
        ):
            rows.return_value.filter.return_value = []
            accounts.return_value.filter.return_value.order_by.return_value = []
            results = CoworkingService.book_many.__wrapped__(
                target_users=[self.user, self.user], booking_date=self.day, created_by_slack_id="UADMIN",
            )
        self.assertEqual(len(results), 1)
        booking, created = results[0]
        self.assertTrue(created)
        self.assertTrue(booking.arcade_pass)
        self.redeem.assert_called_once_with(self.user, "coworking", 4, str(booking.pk))
        self.spend.assert_not_called()

    def test_cancellation_restores_only_the_pass_once_before_cutoff(self):
        for refundable in (True, False):
            booking, _ = self.book()
            with (
                self.subTest(refundable=refundable),
                patch.object(CoworkingBooking.objects, "values") as snapshots,
                patch.object(CoworkingBooking.objects, "select_for_update") as rows,
                patch.object(User.objects, "filter") as owners,
                patch("roo.services.is_points_admin", return_value=False),
                patch.object(CoworkingService, "is_refundable", return_value=refundable),
                patch.object(arcade_passes, "restore", return_value=True) as restore,
                patch.object(PointsService, "refund") as refund,
            ):
                snapshots.return_value.get.return_value = {"date": self.day, "user_id": self.user.pk}
                rows.return_value.get.return_value = booking
                owners.return_value.values_list.return_value.first.return_value = self.user.pk
                for _ in range(2):
                    row, refunded = CoworkingService._cancel_once.__wrapped__(
                        str(booking.pk), self.user.slack_id,
                    )
                    self.assertEqual(row.status, "cancelled")
                    self.assertFalse(refunded)
                refund.assert_not_called()
                if refundable:
                    restore.assert_called_once_with(self.user, "coworking", str(booking.pk))
                else:
                    restore.assert_not_called()

    def test_blocked_committee_cancellation_does_not_change_booking_or_restore_pass(self):
        booking, _ = self.book()
        self.save.reset_mock()
        with (
            patch.object(CoworkingBooking.objects, "values") as snapshots,
            patch.object(CoworkingBooking.objects, "select_for_update") as rows,
            patch.object(User.objects, "filter") as owners,
            patch("roo.services.is_points_admin", return_value=False),
            patch.object(CoworkingService, "_check_cancellation_coverage",
                         side_effect=LastCommitteeCancellationBlocked(self.day)),
            patch.object(arcade_passes, "restore") as restore,
            patch.object(PointsService, "refund") as refund,
        ):
            snapshots.return_value.get.return_value = {"date": self.day, "user_id": self.user.pk}
            rows.return_value.get.return_value = booking
            owners.return_value.values_list.return_value.first.return_value = self.user.pk
            with self.assertRaises(LastCommitteeCancellationBlocked):
                CoworkingService._cancel_once.__wrapped__(str(booking.pk), self.user.slack_id)
        self.assertEqual(booking.status, "booked")
        self.assertIsNone(booking.cancelled_at)
        self.save.assert_not_called()
        restore.assert_not_called()
        refund.assert_not_called()


