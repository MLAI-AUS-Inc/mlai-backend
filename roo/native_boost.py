"""Admit paid boosts and reviewed recaps from the native MLAI Chat relay.

The Chat relay asks ``NativeBoostPostAdmissionService.admit`` before it stores
a native top-level post in the boost channel, and calls ``refund`` when the
store then fails. The charge is one ``Ledger`` row keyed by the Nostr event id,
so a retried publish is charged once. Recaps reuse the Volunteer review and source receipt tables.

Prices come from ``BoostPostAdmissionService.price_for``: 8 Roo, or 4 with a
ready monthly update. There is no admin or owner exemption, the same as Slack.
A native post the bridge later mirrors to Slack is approved there against this
charge and never debited twice (``native_origin_for_slack_root``).
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as datetime_timezone

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from core.models import User

from .models import Ledger, PointsAccount

HEX64 = re.compile(r"[0-9a-f]{64}")
NATIVE_STATUS = ("approved", "insufficient_points", "member_unlinked", "disabled", "refunded", "voided")
REFUND_REASONS = frozenset(("store_failed", "charge_uncertain"))
# Keep checking recently finished deliveries in case the Slack link is late.
NATIVE_MIRROR_PENDING_WINDOW = timedelta(minutes=15)
# A mirror delivery that has not finished after this long is treated as stuck,
# so one stuck row cannot hold every later Slack post by its poster.
NATIVE_MIRROR_STALE_DELIVERY_AGE = timedelta(hours=24)
# A delivery can transition from active to recently finished near the age limit.
NATIVE_MIRROR_RETRY_WINDOW = NATIVE_MIRROR_STALE_DELIVERY_AGE + NATIVE_MIRROR_PENDING_WINDOW
NATIVE_MIRROR_RETRY_AFTER_SECONDS = 15
VOID_TOMBSTONE_SECONDS = 86400
REFUND_DESCRIPTIONS = {
    "store_failed": "Boost My Startup post refund (MLAI Chat store failed)",
    "charge_uncertain": "Boost My Startup post refund (MLAI Chat charge uncertain)",
}


def _community():
    from community_chat.volunteer.access import community_id
    return community_id()


def native_charge_key(event_id: str) -> str:
    """Ledger idempotency key of the charge for one native event.

    ``boost_post:native:`` cannot collide with the Slack ``boost_post:boost-post:``.
    """
    return f"boost_post:native:{_community()}:{event_id}"


def native_refund_key(event_id: str) -> str:
    """Ledger idempotency key of the refund for one native event."""
    return f"boost_post_refund:native:{_community()}:{event_id}"


def _void_cache_key(event_id: str) -> str:
    return f"native_boost_void:{_community()}:{event_id}"


class NativeMirrorPendingError(Exception):
    """A charged native post is still being linked to its Slack copy; retry."""


class InvalidNativeBoostError(ValueError):
    """The relay sent an invalid native boost request."""


class NativeBoostConflictError(ValueError):
    """The event id is already bound to another member's charge."""


@dataclass(frozen=True)
class NativeBoostDecision:
    """The relay-facing result of one native boost admission."""

    status: str
    charged_points: int | None = None
    base_cost_points: int = 8
    discount_cost_points: int = 4
    discount_applied: bool = False
    balance_before: int | None = None
    new_balance: int | None = None
    ledger_entry_id: int | None = None
    idempotent_replay: bool = False
    dry_run: bool = False


def native_boost_route(event_id):
    """Return the durable route of an admitted native root."""
    from .native_boost_recaps import live_native_recap

    if not isinstance(event_id, str) or not HEX64.fullmatch(event_id):
        return None
    if live_native_charge(event_id):
        return "paid"
    if live_native_recap(event_id):
        return "recap"
    return None


def live_native_charge(event_id: str):
    """Return the unrefunded native charge ledger for ``event_id``, or None."""
    if not isinstance(event_id, str) or not HEX64.fullmatch(event_id):
        return None
    ledger = (
        Ledger.objects.select_related("user")
        .filter(idempotency_key=native_charge_key(event_id), kind="SPEND", source="TOOLS")
        .first()
    )
    if ledger is None or ledger.service_refunds.exists():
        return None
    return ledger


def native_origin_for_slack_root(
    *, channel_id: str, root_message_ts: str, poster_slack_id: str,
    retrying_native_mirror: bool = False,
):
    """Return ``(nostr_event_id or None, in_flight)`` for one Slack root.

    A ``buzz -> slack`` message link is the evidence that the Slack root is a
    native Chat post. Before the link exists, an unlinked ``create`` delivery
    by this poster (still in progress or retrying, or finished within
    ``NATIVE_MIRROR_PENDING_WINDOW``) whose native event already has a live
    charge means the mirror is in flight, so the caller must wait instead of
    charging.
    """
    from django.db.models import Q

    from integrations.models import (
        CommunityBridgeDelivery,
        CommunityBridgeDeliveryStatus,
        CommunityBridgeMessageLink,
    )
    from integrations.services.community_bridge.public_echo import _command_lookup

    room_links = CommunityBridgeMessageLink.objects.filter(
        source_platform="buzz",
        destination_platform="slack",
        destination_channel_id=channel_id,
        source_parent_message_id="",
    )
    exact_link = room_links.filter(destination_message_id=root_message_ts).order_by("id")
    event_id = exact_link.values_list("source_message_id", flat=True).first()
    if event_id is not None:
        from .boost_verification import moderation_enabled, native_work

        if moderation_enabled() and not native_boost_route(event_id) and native_work(event_id).exists():
            return event_id, True
        return event_id, False
    # For a root already classified as ambiguous, keep the original delivery
    # candidates when they age out. An unlinked charge still needs reconciliation.
    reference_time = timezone.now()
    if retrying_native_mirror:
        try:
            root_time = datetime.fromtimestamp(int(root_message_ts.split(".")[0]), tz=datetime_timezone.utc)
        except (OverflowError, ValueError, OSError):
            root_time = reference_time
        reference_time = min(reference_time, root_time)

    in_progress = Q(
        status__in=(
            CommunityBridgeDeliveryStatus.PENDING,
            CommunityBridgeDeliveryStatus.WAITING_FOR_PARENT,
            CommunityBridgeDeliveryStatus.PROCESSING,
            CommunityBridgeDeliveryStatus.FAILED,
        ),
        created_at__gte=reference_time - NATIVE_MIRROR_STALE_DELIVERY_AGE,
    )
    recently_done = Q(
        status__in=(CommunityBridgeDeliveryStatus.COMPLETED, CommunityBridgeDeliveryStatus.DEAD),
        updated_at__gte=reference_time - NATIVE_MIRROR_PENDING_WINDOW,
    )
    candidates = list(
        CommunityBridgeDelivery.objects.filter(
            source_platform="buzz",
            target_platform="slack",
            delivery_type="create",
            target_channel_id=channel_id,
            source_parent_message_id="",
        )
        .filter(in_progress | recently_done)
        .filter(_command_lookup("actor__slack_user_id", poster_slack_id))
        .order_by("-id")
        .values_list("source_message_id", flat=True)[:50]
    )
    candidates = [event_id for event_id in candidates if HEX64.fullmatch(event_id or "")]
    linked = set(
        room_links.filter(source_message_id__in=candidates)
        .values_list("source_message_id", flat=True)
    )
    # The exact link can commit during the candidate scan. Prefer it to
    # falling through to an ordinary Slack debit after excluding linked rows.
    event_id = exact_link.values_list("source_message_id", flat=True).first()
    if event_id is not None:
        return event_id, False
    pending = [event_id for event_id in candidates if event_id not in linked]
    charged = Ledger.objects.filter(
        idempotency_key__in=[native_charge_key(event_id) for event_id in pending],
        kind="SPEND",
        source="TOOLS",
        service_refunds__isnull=True,
    ).exists()
    if charged:
        return None, True
    from .native_boost_recaps import live_native_recap
    return None, any(live_native_recap(event_id) for event_id in pending)


def _refund_lock_candidates(key, public_key):
    """Return the member ids a refund must lock before its decisive lookup.

    The charge's owner when one exists. Otherwise the verified device's
    member, or, when the device was unlinked mid-admit, every member that
    ever held this key, so an admission still running is waited for.
    """
    from community_chat.models import CommunityChatDevice

    peek = Ledger.objects.filter(idempotency_key=key).only("user_id").first()
    if peek is not None:
        return [peek.user_id]
    user = _verified_user(public_key)
    if user is not None:
        return [user.pk]
    return sorted(set(CommunityChatDevice.objects.filter(public_key=public_key).values_list("user_id", flat=True)))


def _validate_identity(event_id, public_key):
    if not isinstance(event_id, str) or not HEX64.fullmatch(event_id):
        raise InvalidNativeBoostError("event_id is invalid")
    if not isinstance(public_key, str) or not HEX64.fullmatch(public_key):
        raise InvalidNativeBoostError("public_key is invalid")


class _VoidedDuringAdmit(Exception):
    """Rolls back a charge whose event a refund tombstoned meanwhile."""


def _verified_user(public_key):
    from community_chat.permissions import verified_device_user
    return verified_device_user(public_key)


class NativeBoostPostAdmissionService:
    """Price, charge and refund native MLAI Chat boost root posts."""

    @classmethod
    @transaction.atomic
    def admit(
        cls, *, event_id: str, public_key: str, channel_id: str,
        dry_run: bool = False, recap_text: str | None = None,
    ) -> NativeBoostDecision:
        """Charge one native root post once, or say why it may not be stored.

        ``dry_run`` returns the same decision and writes nothing. A replay of
        a charged event returns its charge again with ``idempotent_replay``.
        """
        from .services import BoostPostAdmissionService, InsufficientBalanceError, PointsService

        base = BoostPostAdmissionService.BASE_COST_POINTS
        discount = BoostPostAdmissionService.DISCOUNT_COST_POINTS
        _validate_identity(event_id, public_key)
        if channel_id != settings.COMMUNITY_CHAT_BOOST_CHANNEL_ID:
            raise InvalidNativeBoostError("channel_id is not the boost channel")
        user = _verified_user(public_key)
        if user is None:
            return NativeBoostDecision(status="member_unlinked", base_cost_points=base,
                                       discount_cost_points=discount, dry_run=dry_run)
        if not dry_run:
            user = User.objects.select_for_update().get(pk=user.pk)

        key = native_charge_key(event_id)
        existing = Ledger.objects.filter(idempotency_key=key).first()
        if existing is not None:
            if existing.user_id != user.pk or existing.kind != "SPEND" or existing.source != "TOOLS":
                raise NativeBoostConflictError("event_id is already bound to another member")
            if existing.service_refunds.exists():
                return NativeBoostDecision(status="refunded", base_cost_points=base,
                                           discount_cost_points=discount, dry_run=dry_run)
            charged = -existing.delta
            account = PointsAccount.objects.filter(user=user).first()
            return NativeBoostDecision(
                status="approved", charged_points=charged, base_cost_points=base,
                discount_cost_points=discount, discount_applied=charged == discount,
                new_balance=(PointsService.microroo_to_legacy_whole(PointsService.available_for_account(account))
                             if account else None),
                ledger_entry_id=existing.pk, idempotent_replay=True, dry_run=dry_run,
            )
        if cache.get(_void_cache_key(event_id)):
            return NativeBoostDecision(status="voided", base_cost_points=base,
                                       discount_cost_points=discount, dry_run=dry_run)

        if recap_text is not None:
            from .native_boost_recaps import recap_decision

            decision = recap_decision(
                user=user, event_id=event_id, channel_id=channel_id, text=recap_text, dry_run=dry_run,
            )
            return NativeBoostDecision(status=decision, dry_run=dry_run)

        price, discount_applied = BoostPostAdmissionService.price_for(user)
        if dry_run:
            account = PointsAccount.objects.filter(user=user).first()
        else:
            account = PointsAccount.objects.select_for_update().filter(user=user).first()
            if account is None:
                PointsAccount.objects.create(user=user)
                account = PointsAccount.objects.select_for_update().get(user=user)
        balance_before = (PointsService.microroo_to_legacy_whole(PointsService.available_for_account(account))
                          if account else 0)
        refused = NativeBoostDecision(
            status="insufficient_points", charged_points=price, base_cost_points=base,
            discount_cost_points=discount, discount_applied=discount_applied,
            balance_before=balance_before, new_balance=balance_before, dry_run=dry_run,
        )
        if balance_before < price:
            return refused
        if dry_run:
            return NativeBoostDecision(
                status="approved", charged_points=price, base_cost_points=base,
                discount_cost_points=discount, discount_applied=discount_applied,
                balance_before=balance_before, new_balance=balance_before - price, dry_run=True,
            )
        try:
            with transaction.atomic():
                ledger, _ = PointsService.spend(
                    user=user, delta=price, source="TOOLS",
                    description="Boost My Startup post approval (MLAI Chat)",
                    created_by_slack_id="MLAI_CHAT", idempotency_key=key,
                    reference_type="BOOST_POST", reference_id=f"native:{event_id}",
                )
                # A refund that could not wait for this admission (no device
                # row left to lock) leaves a tombstone: drop the charge.
                if cache.get(_void_cache_key(event_id)):
                    raise _VoidedDuringAdmit
        except InsufficientBalanceError:
            return refused
        except _VoidedDuringAdmit:
            return NativeBoostDecision(status="voided", base_cost_points=base,
                                       discount_cost_points=discount, dry_run=dry_run)
        return NativeBoostDecision(
            status="approved", charged_points=price, base_cost_points=base,
            discount_cost_points=discount, discount_applied=discount_applied,
            balance_before=balance_before, new_balance=balance_before - price, ledger_entry_id=ledger.pk,
        )

    @classmethod
    @transaction.atomic
    def refund(cls, *, event_id: str, public_key: str, reason: str) -> str:
        """Refund a native charge whose post was not stored, exactly once.

        Returns ``refunded``, ``already_refunded`` or ``no_charge``. With no
        charge it leaves a tombstone, so a slow charge still in flight is
        refused (``voided``) instead of landing after the relay gave up.
        """
        from .services import PointsService

        _validate_identity(event_id, public_key)
        if reason not in REFUND_REASONS:
            raise InvalidNativeBoostError("reason is invalid")
        key = native_charge_key(event_id)
        # Lock the member before looking for the charge, so a refund cannot
        # miss an admission that is still uncommitted and tombstone past it.
        owner_ids = _refund_lock_candidates(key, public_key)
        if owner_ids:
            list(User.objects.select_for_update().filter(pk__in=owner_ids).order_by("pk").values_list("pk"))
        original = Ledger.objects.filter(idempotency_key=key).first()
        if original is None:
            from .native_boost_recaps import void_recap

            recap = void_recap(event_id, owner_ids)
            if recap is not None:
                return recap
            cache.add(_void_cache_key(event_id), 1, VOID_TOMBSTONE_SECONDS)
            return "no_charge"
        if original.user_id not in owner_ids:
            raise NativeBoostConflictError("event_id is already bound to another member")
        _, created = PointsService.refund(
            user=original.user, delta=-original.delta, source="TOOLS",
            description=REFUND_DESCRIPTIONS[reason], created_by_slack_id="MLAI_CHAT",
            idempotency_key=native_refund_key(event_id), reference_type="BOOST_POST",
            reference_id=f"native:{event_id}", original_spend_key=key,
        )
        return "refunded" if created else "already_refunded"
