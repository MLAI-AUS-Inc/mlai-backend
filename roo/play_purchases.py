"""Account-locked Google Play grants, refunds and recovery."""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .apple_purchases import apply_digital_credit
from .models import GooglePlayPurchase, Ledger, PointsAccount
from .play_verification import PRODUCTS, InvalidPurchase, binding, configured


def is_tester(user):
    return str(user.community_chat_profile_id) in settings.MLAI_PLAY_TEST_ACCOUNT_TOKENS


def remaining_test_credit(user):
    credited = GooglePlayPurchase.objects.filter(user=user, test=True).aggregate(
        total=Sum("granted_microroo"),
    )["total"] or 0
    return max(100_000_000 - credited, 0)


def catalogue(user):
    test = is_tester(user)
    enabled = settings.MLAI_PLAY_TEST_SALES_ENABLED if test else settings.MLAI_PLAY_SALES_ENABLED
    if not enabled or not configured():
        return []
    remaining = remaining_test_credit(user) if test else None
    return [
        {"id": sku, "microroo": value} for sku, value in PRODUCTS.items()
        if remaining is None or remaining >= value
    ]


def _post(row, account, amount):
    if amount > 0:
        apply_digital_credit(account, amount)
        action = "credited"
    else:
        removed = min(account.digital_balance_microroo, -amount)
        account.digital_balance_microroo -= removed
        account.digital_refund_debt_microroo += -amount - removed
        action = "refunded"
    account.save(update_fields=["digital_balance_microroo", "digital_refund_debt_microroo", "updated_at"])
    return Ledger.objects.create(
        user_id=row.user_id, kind="ADJUST", source="purchased_topup", delta=0,
        delta_microroo=0, digital_delta_microroo=amount, reference_type="PLAY_IAP",
        reference_id=row.fingerprint, description=f"Google Play digital points {action}",
        idempotency_key=f"play:{action}:{row.fingerprint}",
    )


@transaction.atomic
def grant(user, receipt):
    """Sale pause stops new offers, never recovery of already paid purchases."""
    user = get_user_model().objects.select_for_update().get(pk=user.pk)
    if not user.is_active or receipt.owner != binding(user):
        raise InvalidPurchase("play_account_mismatch")
    row = GooglePlayPurchase.objects.select_for_update().filter(pk=receipt.fingerprint).first()
    if row:
        if (row.user_id, row.owner, row.product, row.test) != (
            user.pk, receipt.owner, receipt.product, receipt.test,
        ):
            raise InvalidPurchase("play_receipt_mismatch")
        return row
    if receipt.consumed:
        raise InvalidPurchase("play_already_consumed")
    if receipt.test != is_tester(user):
        raise InvalidPurchase("play_environment_mismatch")
    amount = PRODUCTS[receipt.product]
    if receipt.test and amount > remaining_test_credit(user):
        raise InvalidPurchase("play_test_limit")
    account, _ = PointsAccount.objects.get_or_create(user=user)
    account = PointsAccount.objects.select_for_update().get(pk=account.pk)
    row = GooglePlayPurchase(
        fingerprint=receipt.fingerprint, user=user, owner=receipt.owner,
        product=receipt.product, test=receipt.test, granted_microroo=amount,
    )
    row.grant_ledger = _post(row, account, amount)
    row.save(force_insert=True)
    return row


@transaction.atomic
def reverse(fingerprint):
    """Repeatable full refund for single-unit products, including spent credit."""
    uid = GooglePlayPurchase.objects.filter(pk=fingerprint).values_list("user_id", flat=True).first()
    if uid is None:
        return False
    get_user_model().objects.select_for_update().get(pk=uid)
    row = GooglePlayPurchase.objects.select_for_update().get(pk=fingerprint, user_id=uid)
    if row.refunded_at:
        return False
    account = PointsAccount.objects.select_for_update().get(user_id=uid)
    row.reversal_ledger = _post(row, account, -row.granted_microroo)
    row.refunded_at = timezone.now()
    row.save(update_fields=["reversal_ledger", "refunded_at"])
    return True
