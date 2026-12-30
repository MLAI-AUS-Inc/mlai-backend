"""No network, real account, database or StoreKit receipt required."""
from types import SimpleNamespace as Obj
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from community_chat import apple_iap_views as iap, deletion_schedule as jobs
from roo import apple_purchases


@override_settings(APPLE_IAP_ENABLED=True)
class CatalogueTests(SimpleTestCase):
    def catalogue(self, *, admitted=True, sandbox=False, remaining=None):
        account = {"digital_balance_microroo": 12000000, "digital_refund_debt_microroo": 0}
        user = Obj(pk=7, community_chat_profile_id="synthetic")
        with patch.object(iap.PointsAccount, "objects") as accounts, \
                patch.object(iap, "has_community_access", return_value=admitted), \
                patch.object(iap, "sandbox_account", return_value=sandbox), \
                patch.object(iap, "remaining_sandbox_allowance", return_value=remaining) as check:
            accounts.filter.return_value.values.return_value.first.return_value = account
            data = iap.AppleIapView().get(Obj(user=user)).data
            accounts.filter.assert_called_once_with(user_id=user.pk)
            accounts.get_or_create.assert_not_called()
        self.assertEqual(data["digital_balance_microroo"], 12000000)
        self.assertEqual(data["available"], bool(data["products"]))
        if not sandbox:
            check.assert_not_called()
        return sorted(row["microroo"] for row in data["products"])

    def test_normal_pack_sizes(self):
        self.assertEqual(self.catalogue(), [10000000, 20000000, 50000000])

    def test_non_admitted_account_cannot_start_purchase(self):
        self.assertEqual(self.catalogue(admitted=False), [])

    @override_settings(APPLE_IAP_ENABLED=False)
    def test_paused_store_retains_balance(self):
        self.assertEqual(self.catalogue(), [])

    def test_sandbox_prevents_undeliverable_packs(self):
        self.assertEqual(self.catalogue(sandbox=True, remaining=20000000), [10000000, 20000000])
        self.assertEqual(self.catalogue(sandbox=True, remaining=9999999), [])

    def test_lifetime_grants_never_create_negative_allowance(self):
        with patch.object(apple_purchases.AppleIapTransaction, "objects") as manager:
            manager.filter.return_value.aggregate.return_value = {"total": 110000000}
            self.assertEqual(apple_purchases.remaining_sandbox_allowance("synthetic"), 0)
            manager.filter.assert_called_once_with(user="synthetic", environment="Sandbox")


@override_settings(COMMUNITY_CHAT_ACCOUNT_DELETION_WORKER_ENABLED=False,
                   COMMUNITY_CHAT_ACCOUNT_DELETION_NOTICE_ENABLED=False)
class ScheduleTests(SimpleTestCase):
    @patch.object(jobs, "call_command")
    def test_flags_are_independent(self, run):
        self.assertEqual(jobs.scheduled_cleanup()["status"], "disabled")
        self.assertEqual(jobs.scheduled_notices()["status"], "disabled")
        run.assert_not_called()
        with self.settings(COMMUNITY_CHAT_ACCOUNT_DELETION_WORKER_ENABLED=True):
            jobs.scheduled_cleanup()
            jobs.scheduled_notices()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args, ("run_account_deletion_worker",))
        self.assertEqual(run.call_args.kwargs["limit"], 5)
        with self.settings(COMMUNITY_CHAT_ACCOUNT_DELETION_NOTICE_ENABLED=True):
            jobs.scheduled_cleanup()
            jobs.scheduled_notices()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args, ("send_account_deletion_notices",))
