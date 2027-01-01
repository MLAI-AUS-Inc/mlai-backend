"""One spendable Roo wallet. Keep exact funding sources only for reversals."""

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

from .apple_purchases import apply_digital_credit
from .models import Ledger, PointsAccount

DIGITAL_SOURCES = frozenset(("CONTENT_FACTORY", "TOOLS"))


def _ledger(**values):
    """An idempotency race must not apply the in-memory debit a second time."""
    from .services import IdempotencyConflictError, PointsService
    try:
        with transaction.atomic():
            return Ledger.objects.create(**values), True
    except IntegrityError as exc:
        try:
            winner = Ledger.objects.get(idempotency_key=values["idempotency_key"])
        except Ledger.DoesNotExist:
            raise exc
        PointsService._validate_idempotent_ledger(
            winner, user=values["user"], kind=values["kind"], source=values["source"],
            delta=None, delta_microroo=values["delta_microroo"],
            reference_type=values["reference_type"], reference_id=values["reference_id"],
        )
        if "refund_of" in values and winner.refund_of_id != values["refund_of"].pk:
            raise IdempotencyConflictError("Refund key belongs to another charge") from None
        return winner, False


def spendable_balance(account):
    """Net a reversed store payment once without changing lifetime earnings."""
    return max(
        account.balance_microroo + account.digital_balance_microroo
        - account.digital_refund_debt_microroo, 0,
    )


def available_balance(user, account, *, exclude_turn_id=None, exclude_event_redemption_id=None):
    """Spendable microroo after holds, except the one being settled."""
    from .services import PointsService
    return max(spendable_balance(account) - PointsService._reserved_microroo(
        user, exclude_turn_id=exclude_turn_id, exclude_event_redemption_id=exclude_event_redemption_id,
    ), 0)


@transaction.atomic
def spend(*, user, amount, source, description, actor, key, reference_type=None,
          reference_id=None, allow_reserved_turn_id=None, allow_event_redemption_id=None):
    """Debit store, then web, then earned points for every kind of spend."""
    from .services import PointsService, InsufficientBalanceError
    if amount <= 0:
        raise ValueError("A positive Roo Points spend is required")
    get_user_model().objects.select_for_update().get(pk=user.pk)
    existing = Ledger.objects.filter(idempotency_key=key).first()
    if existing:
        PointsService._validate_idempotent_ledger(
            existing, user=user, kind="SPEND", source=source, delta=None,
            delta_microroo=-amount, reference_type=reference_type, reference_id=reference_id,
        )
        return existing, False
    account, _ = PointsAccount.objects.get_or_create(user=user)
    account = PointsAccount.objects.select_for_update().get(pk=account.pk)
    PointsService._ensure_microroo_account(account)
    available = available_balance(
        user, account, exclude_turn_id=allow_reserved_turn_id,
        exclude_event_redemption_id=allow_event_redemption_id,
    )
    if available < amount:
        raise InsufficientBalanceError("Insufficient available Roo Points")
    digital = min(amount, account.digital_balance_microroo)
    general = amount - digital
    purchased = min(general, account.purchased_topup_balance_microroo)
    account.digital_balance_microroo -= digital
    account.balance_microroo -= general
    account.purchased_topup_balance_microroo -= purchased
    # Old wallets may predate earned/purchased attribution.
    account.earned_balance_microroo = max(0, account.earned_balance_microroo - (general - purchased))
    account.lifetime_spent_microroo += amount
    PointsService._sync_legacy_account(account)
    legacy_delta = -(amount // 1_000_000)
    if source not in DIGITAL_SOURCES and amount % 1_000_000:
        # Legacy fractional debits reflect the whole-point boundary crossed.
        legacy_delta = spendable_balance(account) // 1_000_000 - (spendable_balance(account) + amount) // 1_000_000
    ledger, created = _ledger(
        user=user, kind="SPEND", source=source, delta=legacy_delta,
        delta_microroo=-amount, digital_delta_microroo=-digital,
        purchased_delta_microroo=-purchased, description=description,
        created_by_slack_id=actor, idempotency_key=key,
        reference_type=reference_type, reference_id=reference_id,
    )
    if created:
        account.save()
    return ledger, created


@transaction.atomic
def refund(*, user, original_key, amount, source, description, actor, key,
           reference_type=None, reference_id=None, original_id=None,
           legacy_purchased=None, reverse_lifetime_spent=True):
    """Reverse an identified debit once. Old bookings hold their own web allocation."""
    from .services import PointsService, IdempotencyConflictError
    get_user_model().objects.select_for_update().get(pk=user.pk)
    if bool(original_key) == (original_id is not None):
        raise ValueError("Refund requires exactly one original charge")
    lookup = {"pk": original_id} if original_id is not None else {"idempotency_key": original_key}
    original = Ledger.objects.select_for_update().filter(**lookup).first()
    if (original is None or original.user_id != user.pk or original.kind != "SPEND"
            or original.source != source
            or original.delta_microroo != -amount or amount <= 0):
        raise ValueError("Refund must match the original charge")
    existing = Ledger.objects.filter(idempotency_key=key).first()
    if existing:
        PointsService._validate_idempotent_ledger(
            existing, user=user, kind="REFUND", source=source, delta=None,
            delta_microroo=amount, reference_type=reference_type, reference_id=reference_id,
        )
        if existing.refund_of_id not in (None, original.pk):
            raise IdempotencyConflictError("Refund key belongs to another charge")
        return existing, False
    if original.service_refunds.exists():
        raise IdempotencyConflictError("This charge has already been refunded")
    account = PointsAccount.objects.select_for_update().get(user=user)
    PointsService._ensure_microroo_account(account)
    digital = -original.digital_delta_microroo
    purchased = (
        (legacy_purchased or 0)
        if original.purchased_delta_microroo is None else -original.purchased_delta_microroo
    )
    general = amount - digital
    if digital < 0 or purchased < 0 or general < purchased:
        raise ValueError("Original point allocation is invalid")
    apply_digital_credit(account, digital)
    account.balance_microroo += general
    account.purchased_topup_balance_microroo += purchased
    account.earned_balance_microroo += general - purchased
    if reverse_lifetime_spent:
        account.lifetime_spent_microroo = max(0, account.lifetime_spent_microroo - amount)
    PointsService._sync_legacy_account(account)
    result, created = _ledger(
        user=user, kind="REFUND", source=source, delta=amount // 1_000_000,
        delta_microroo=amount, digital_delta_microroo=digital,
        purchased_delta_microroo=purchased, refund_of=original, description=description,
        created_by_slack_id=actor, idempotency_key=key,
        reference_type=reference_type, reference_id=reference_id,
    )
    if created:
        account.save()
    return result, created
