"""Community rules (``community.*``): getting started, chat, coworking, Roo and rewards.

First wave (B6): the approved introduction. Wave 2 (B10): the rest of 01's
``community.`` rules. The Roo and rewards rules live here too (02 §4.5).
"""

from datetime import datetime, time, timedelta

from django.db.models import F, Q

from .base import (
    MELBOURNE, CountRule, FirstRule, Hit, OwnerMap, QualifyingStateRule, Reversal, ReversibleCountRule,
    ReversibleFirstRule, Rule, Source, earlier_holders, first_rows, keyset, local_date, page, reason_for,
)

INTRO_ACTION = "introduce_yourself"


class IntroApproved(Rule):
    """``hello.intro``: the member's first approved ``introduce_yourself`` recognition.

    The recognition has no review timestamp, so the cursor is ``updated_at``
    (an approval saves the row) and the badge is dated by the introduction's
    ``occurred_at``. A row updated again later is seen again; the held check
    and the "first" check make that a no-op.
    """

    id = "community.intro_approved"
    version = 1
    badge_ids = ("hello.intro",)

    def source_model(self):
        from ...models import VolunteerRecognition

        return VolunteerRecognition

    def qualifying(self):
        from ...access import community_id

        return self.source_model().objects.filter(
            community=community_id(), action_key=INTRO_ACTION, status="approved",
        )

    def scan(self, *, after, until, limit):
        base = self.qualifying()
        rows = list(keyset(base, "updated_at", after, until)
                    .values("pk", "updated_at", "occurred_at", "user_id")[:limit + 1])
        rows, cursor, more = page(rows, limit, "updated_at")
        earlier = earlier_holders(base, "user_id", "occurred_at", rows, "user_id", "occurred_at")
        hits = [
            Hit(row["user_id"], "hello.intro", None, min(row["occurred_at"], row["updated_at"]),
                f"volunteer.recognition:{row['pk']}", reason_for("hello.intro"))
            for row in first_rows(rows, "user_id", earlier)
        ]
        return hits, cursor, more

    def reversals(self, *, holders):
        """The introduction was reversed: no approved introduction is left."""
        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        still = set(self.qualifying().filter(user_id__in=sorted(user_ids)).values_list("user_id", flat=True))
        return [Reversal(user_id, badge_id, tier, "reversed")
                for user_id, badge_id, tier in holders if user_id not in still]


NATIVE_PLATFORMS = ("macos", "windows", "linux", "ios", "android")
SETTLE_DAYS = timedelta(days=7)
TOP_PRIZES = ("codex_credits", "event_ticket")


def _scope():
    from ...access import community_id

    return community_id()


def _recognitions(action):
    from ...models import VolunteerRecognition

    return VolunteerRecognition.objects.filter(community=_scope(), action_key=action, status="approved")


def _recognition_model():
    from ...models import VolunteerRecognition

    return VolunteerRecognition


def _receipt_model():
    from ...models import VolunteerSourceReceipt

    return VolunteerSourceReceipt


def _ledger_model():
    from roo.models import Ledger

    return Ledger


def kept_after_settling(undone_field, true_field):
    """Not undone, or undone at least 7 days after it became true (01 §2 "within 7 days")."""
    return Q(**{f"{undone_field}__isnull": True}) | Q(**{f"{undone_field}__gte": F(true_field) + SETTLE_DAYS})


class MemberOnboarded(ReversibleFirstRule):
    """``member.onboarded``: an approved join form.

    Dated by ``reviewed_at``, else ``submitted_at``, else the member's first
    verified device (members who already had access); skipped with none.
    """

    id = "community.member_onboarded"
    badge = "member.onboarded"
    reason_code = "membership_ended"

    def _model(self):
        from community_chat.models import CommunityMemberProfile

        return CommunityMemberProfile

    def _query(self):
        from django.db.models import OuterRef, Subquery
        from django.db.models.functions import Coalesce

        from community_chat.models import CommunityChatDevice

        first_device = Subquery(CommunityChatDevice.objects.filter(
            user_id=OuterRef("user_id"), status="verified", verified_at__isnull=False,
        ).order_by("verified_at").values("verified_at")[:1])
        return (self._model().objects.filter(status="approved")
                .annotate(onboarded_at=Coalesce("reviewed_at", "submitted_at", first_device))
                .filter(onboarded_at__isnull=False))

    def sources(self):
        return (Source("community_chat.communitymemberprofile", self._model, self._query,
                       ts="onboarded_at", user="user_id"),)

    def keep_sources(self):
        return (Source("community_chat.communitymemberprofile", self._model,
                       lambda: self._model().objects.exclude(status__in=("suspended", "rejected")),
                       ts="created_at", user="user_id"),)


class AppInstalled(ReversibleFirstRule):
    """``app.installed``: a verified desktop or phone device (web sign-ins do not count)."""

    id = "community.app_installed"
    badge = "app.installed"
    reason_code = "device_revoked"

    def _model(self):
        from community_chat.models import CommunityChatDevice

        return CommunityChatDevice

    def _query(self):
        return self._model().objects.filter(
            platform__in=NATIVE_PLATFORMS, verified_at__isnull=False,
        ).filter(Q(status="verified", revoked_at__isnull=True) | Q(revoked_at__gte=F("verified_at") + SETTLE_DAYS))

    def sources(self):
        return (Source("community_chat.communitychatdevice", self._model, self._query, ts="verified_at", user="user_id"),)


class AccountLinked(ReversibleFirstRule):
    """``account.linked``: a verified Slack identity link, not revoked within 7 days."""

    id = "community.account_linked"
    badge = "account.linked"
    reason_code = "disconnected"

    def _model(self):
        from integrations.models import CommunityBridgeIdentityLink

        return CommunityBridgeIdentityLink

    def _query(self):
        return self._model().objects.filter(user__isnull=False, verified_at__isnull=False).filter(
            kept_after_settling("revoked_at", "verified_at"))

    def sources(self):
        return (Source("integrations.communitybridgeidentitylink", self._model, self._query,
                       ts="verified_at", user="user_id"),)


ANNIVERSARY_EPOCH = datetime(2000, 1, 1, tzinfo=MELBOURNE)


class MemberAnniversary(Rule):
    """``member.anniversary`` (state rule): each year since the member first took part, while still active.

    The anchor is the earliest of the first approved introduction, the first
    verified device and the first check-in (never ``date_joined``). Tier N
    needs at least one dated activity (a receipt, a check-in or a verified
    device) in the 12 months before the Nth anniversary. Each run scans up to
    ``row_cap`` members in pk order from the stored pointer, wrapping around.
    """

    id = "community.member_anniversary"
    version = 1
    badge_ids = ("member.anniversary",)
    kind = "state"

    def source_model(self):
        from django.contrib.auth import get_user_model

        return get_user_model()

    def _anchors(self, user_ids, until):
        from django.db.models import Min

        from community_chat.models import CommunityChatDevice

        from ...models import VolunteerAttendance

        anchors = {}
        reads = (
            (_recognitions("introduce_yourself"), "user_id", "occurred_at"),
            (CommunityChatDevice.objects.filter(status="verified", verified_at__isnull=False), "user_id", "verified_at"),
            (VolunteerAttendance.objects.filter(community=_scope()), "user_id", "checked_in_at"),
        )
        for query, user_field, ts in reads:
            for user_id, first in (query.filter(**{f"{user_field}__in": user_ids, f"{ts}__lt": until})
                                   .values(user_field).annotate(first=Min(ts)).order_by(user_field)
                                   .values_list(user_field, "first")[:len(user_ids)]):
                if first is not None and (user_id not in anchors or first < anchors[user_id]):
                    anchors[user_id] = first
        return anchors

    def _active_months(self, user_ids, until):
        """``{user_id: {(year, month), ...}}`` months with a dated activity. Bounded per member."""
        from django.db.models.functions import TruncMonth

        from community_chat.models import CommunityChatDevice

        from ...models import VolunteerAttendance

        months = {}
        reads = (
            (_receipt_model().objects.filter(community=_scope()), "actor_id", "occurred_at"),
            (VolunteerAttendance.objects.filter(community=_scope()), "user_id", "checked_in_at"),
            (CommunityChatDevice.objects.filter(status="verified", verified_at__isnull=False), "user_id", "verified_at"),
        )
        for query, user_field, ts in reads:
            rows = (query.filter(**{f"{user_field}__in": user_ids, f"{ts}__lt": until})
                    .annotate(month=TruncMonth(ts, tzinfo=MELBOURNE)).values_list(user_field, "month")
                    .distinct().order_by(user_field, "month")[:len(user_ids) * 120])
            for user_id, month in rows:
                if month is not None:
                    months.setdefault(user_id, set()).add((month.year, month.month))
        return months

    def scan(self, *, after, until, limit):
        from ..catalogue import tiers

        after_pk = after[1] if after is not None else None
        query = self.source_model().objects.order_by("pk")
        if after_pk is not None:
            query = query.filter(pk__gt=after_pk)
        user_ids = list(query.values_list("pk", flat=True)[:limit + 1])
        more = len(user_ids) > limit
        user_ids = user_ids[:limit]
        # At the end of the members, wrap: the next run starts from the first member.
        cursor = (ANNIVERSARY_EPOCH, user_ids[-1]) if more else (ANNIVERSARY_EPOCH, None)
        if not user_ids:
            return [], cursor, False
        anchors = self._anchors(user_ids, until)
        months = self._active_months(sorted(anchors), until) if anchors else {}
        today = local_date(until - timedelta(microseconds=1))
        hits = []
        for user_id in sorted(anchors):
            start = local_date(anchors[user_id])
            for years in tiers("member.anniversary"):
                try:
                    day = start.replace(year=start.year + years)
                except ValueError:   # 29 Feb
                    day = start.replace(year=start.year + years, day=28)
                if day > today:
                    break
                window = {(day.year - 1, month) for month in range(day.month, 13)} | {
                    (day.year, month) for month in range(1, day.month + 1)}
                if not window & months.get(user_id, set()):
                    continue
                hits.append(Hit(user_id, "member.anniversary", years,
                                datetime.combine(day, time.min, tzinfo=MELBOURNE),
                                f"community.anniversary:{user_id}:{years}", reason_for("member.anniversary", years)))
        return hits, cursor, more


class HelpfulAnswers(ReversibleCountRule):
    """``community.answer``: answers marked helpful, counted by distinct askers."""

    id = "community.helpful_answers_distinct_askers"
    tiered_badge = "community.answer"
    reason_code = "reversed"

    def sources(self):
        return (Source("volunteer.recognition", _recognition_model,
                       lambda: _recognitions("helpful_answer").filter(source_receipts__actor__isnull=False),
                       ts="occurred_at", user="user_id", unit="source_receipts__actor_id"),)


class SlackOwners(OwnerMap):
    """Slack user ids to members through verified, unrevoked identity links."""

    def _links(self):
        from integrations.models import CommunityBridgeIdentityLink

        return CommunityBridgeIdentityLink.objects.filter(user__isnull=False, verified_at__isnull=False,
                                                          revoked_at__isnull=True)

    def to_users(self, keys):
        keys = sorted(key for key in keys if key)
        if not keys:
            return {}
        return dict(self._links().filter(slack_user_id__in=keys).values_list("slack_user_id", "user_id")[:len(keys) * 2])

    def for_users(self, user_ids):
        if not user_ids:
            return {}
        return dict(self._links().filter(user_id__in=sorted(user_ids)).values_list("slack_user_id", "user_id")
                    [:len(user_ids) * 4])


class ChatDays(CountRule):
    """``community.regular``: distinct Melbourne days with a human message (Slack bridge or the relay)."""

    id = "community.chat_days"
    tiered_badge = "community.regular"

    def _slack(self):
        from django.db.models.functions import TruncDate

        from integrations.models import CommunityBridgeMessageLink

        return (CommunityBridgeMessageLink.objects.filter(source_platform="slack", source_deleted_at__isnull=True)
                .exclude(source_author_id="")
                # A missing subtype is a human message: the explicit "is not null" keeps a NULL
                # comparison from excluding it.
                .exclude(Q(source_payload__event__subtype="bot_message")
                         & Q(source_payload__event__subtype__isnull=False))
                .filter(source_payload__event__bot_id__isnull=True)
                .annotate(day=TruncDate("created_at", tzinfo=MELBOURNE)))

    def _relay(self):
        from django.db.models.functions import TruncDate

        return (_receipt_model().objects.filter(community=_scope(), origin="relay", kind__in=("post", "reply"),
                                                actor__isnull=False)
                .exclude(status="ineligible").annotate(day=TruncDate("occurred_at", tzinfo=MELBOURNE)))

    def sources(self):
        from integrations.models import CommunityBridgeMessageLink

        return (
            Source("integrations.communitybridgemessagelink", lambda: CommunityBridgeMessageLink, self._slack,
                   ts="created_at", user="source_author_id", unit="day", owners=SlackOwners()),
            Source("volunteer.sourcereceipt", _receipt_model, self._relay, ts="occurred_at", user="actor_id",
                   unit="day"),
        )


LINK_LOVE = r"^link_love:[A-Z0-9]+:[0-9]{10,}\.[0-9]+:"


class BoostedPosts(ReversibleCountRule):
    """``community.boost``: distinct boosted posts (native boosts plus Slack link-love), never reactions."""

    id = "community.boosts_distinct_posts"
    tiered_badge = "community.boost"
    reason_code = "boost_undone"

    def _ledger(self):
        return _ledger_model().objects.filter(
            user__isnull=False, kind="EARN", source="EVENT", delta_microroo=2_000_000, description="link-love",
            idempotency_key__regex=LINK_LOVE, service_refunds__isnull=True,
        )

    def sources(self):
        return (
            Source("roo.ledger", _ledger_model, self._ledger, ts="created_at", user="user_id"),
            Source("volunteer.recognition", _recognition_model, lambda: _recognitions("boost_startup"),
                   ts="occurred_at", user="user_id", unit="outcome_key"),
        )


class CoworkingDays(ReversibleCountRule):
    """``cowork.first`` and ``cowork.regular``: past booked coworking days (either booking source)."""

    id = "community.coworking_days"
    tiered_badge = "cowork.regular"
    single = (("cowork.first", 1),)
    reason_code = "cancelled"

    def _model(self):
        from roo.models import CoworkingBooking

        return CoworkingBooking

    def sources(self):
        return (Source("roo.coworkingbooking", self._model,
                       lambda: self._model().objects.filter(status="booked", cancelled_at__isnull=True,
                                                            user__isnull=False),
                       ts="date", user="user_id", unit="date", date_ts=True),)


class MeetingRoomUsed(FirstRule):
    """``room.booked``: a meeting room booking that has ended (not cancelled)."""

    id = "community.meeting_room_used"
    badge = "room.booked"

    def _model(self):
        from roo.models import MeetingRoomBooking

        return MeetingRoomBooking

    def sources(self):
        return (Source("roo.meetingroombooking", self._model,
                       lambda: self._model().objects.filter(status="booked", cancelled_at__isnull=True),
                       ts="ends_at", user="user_id"),)


class RooPurchased(ReversibleFirstRule):
    """``roo.topup``: paid Roo points (Stripe) or a production App Store purchase that granted Roo."""

    id = "community.roo_purchased"
    badge = "roo.topup"
    reason_code = "refunded"

    def sources(self):
        from roo.apple_models import AppleIapTransaction
        from roo.models import PointsPurchase

        return (
            Source("roo.appleiaptransaction", lambda: AppleIapTransaction,
                   lambda: AppleIapTransaction.objects.filter(user__isnull=False, environment="Production",
                                                              revoked_at__isnull=True, grant_ledger__isnull=False),
                   ts="purchased_at", user="user_id"),
            Source("roo.pointspurchase", lambda: PointsPurchase,
                   lambda: PointsPurchase.objects.filter(user__isnull=False, status="paid", paid_at__isnull=False),
                   ts="paid_at", user="user_id"),
        )


class RewardFulfilled(FirstRule):
    """``roo.reward``: a fulfilled reward redemption."""

    id = "community.reward_fulfilled"
    badge = "roo.reward"

    def sources(self):
        from roo.models import RewardRedemption

        return (Source("roo.rewardredemption", lambda: RewardRedemption,
                       lambda: RewardRedemption.objects.filter(status="fulfilled", fulfilled_at__isnull=False),
                       ts="fulfilled_at", user="user_id"),)


class MerchFulfilled(ReversibleFirstRule):
    """``merch.first``: an approved ``buy_merch`` recognition (fulfilled, not refunded, at ingest)."""

    id = "community.merch_fulfilled"
    badge = "merch.first"
    reason_code = "reversed"

    def sources(self):
        return (Source("volunteer.recognition", _recognition_model, lambda: _recognitions("buy_merch"),
                       ts="occurred_at", user="user_id"),)


class WardrobeSpend(ReversibleFirstRule):
    """``roo.wardrobe``: a first Roo wardrobe purchase that was not refunded."""

    id = "community.roo_wardrobe_spend"
    badge = "roo.wardrobe"
    reason_code = "refunded"

    def sources(self):
        return (Source("roo.ledger", _ledger_model,
                       lambda: _ledger_model().objects.filter(user__isnull=False, reference_type="ROO_WARDROBE",
                                                              kind="SPEND", service_refunds__isnull=True),
                       ts="created_at", user="user_id"),)


def _rounds():
    return _receipt_model().objects.filter(community=_scope(), origin="mlai_arcade", kind="round",
                                           status="revealed", actor__isnull=False)


class ArcadeRoundRevealed(FirstRule):
    """``arcade.spin``: a first revealed arcade round (dated when revealed)."""

    id = "community.arcade_round_revealed"
    badge = "arcade.spin"

    def sources(self):
        return (Source("volunteer.sourcereceipt", _receipt_model, _rounds, ts="updated_at", user="actor_id"),)


class ArcadeTopPrize(FirstRule):
    """``arcade.jackpot``: a revealed round that won a top prize."""

    id = "community.arcade_top_prize"
    badge = "arcade.jackpot"

    def sources(self):
        return (Source("volunteer.sourcereceipt", _receipt_model,
                       lambda: _rounds().filter(metadata__prize__in=list(TOP_PRIZES)),
                       ts="updated_at", user="actor_id"),)


PROFILE_ABOUT_MIN = 40


class ProfileComplete(QualifyingStateRule):
    """``profile.complete`` (Auto+, state rule): a bio of 40 or more characters and a photo the member set.

    ``avatar_set_by_member_at`` is written only when the member changes their
    photo through the account profile (B10a); a photo copied from Slack never
    sets it. The bio is undated, so the badge is dated when first noticed.
    Not reversible.
    """

    id = "community.profile_complete"
    version = 1
    badge_ids = ("profile.complete",)
    fields = ("pk",)

    def source_model(self):
        from django.contrib.auth import get_user_model

        return get_user_model()

    def qualifying(self):
        from django.db.models.functions import Length, Trim

        return (self.source_model().objects.filter(avatar_set_by_member_at__isnull=False, about__isnull=False)
                .exclude(avatar_url__isnull=True).exclude(avatar_url="")
                .annotate(about_length=Length(Trim("about"))).filter(about_length__gte=PROFILE_ABOUT_MIN))

    def hit_for(self, row, noticed):
        return Hit(row["pk"], "profile.complete", None, noticed, f"core.user:{row['pk']}",
                   reason_for("profile.complete"))


RULES = (
    IntroApproved(), MemberOnboarded(), AppInstalled(), AccountLinked(), MemberAnniversary(), HelpfulAnswers(),
    ChatDays(), BoostedPosts(), CoworkingDays(), MeetingRoomUsed(), RooPurchased(), RewardFulfilled(),
    MerchFulfilled(), WardrobeSpend(), ArcadeRoundRevealed(), ArcadeTopPrize(), ProfileComplete(),
)
