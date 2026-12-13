"""Community rules (``community.*``): getting started, chat, coworking, Roo and rewards.

First wave (B6): the approved introduction. Wave 2 (B10): the rest of 01's
``community.`` rules. The Roo and rewards rules live here too (02 §4.5).
"""

from datetime import datetime, time, timedelta

from django.db.models import F, Q

from .base import (
    MELBOURNE, CountRule, FirstRule, Hit, QualifyingStateRule, Reversal, ReversibleCountRule,
    ReversibleFirstRule, Rule, Source, earlier_holders, first_rows, keyset, keyset_values, local_date, page, reason_for,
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
TOP_PRIZES = ("codex_credits", "event_ticket", "mentorship", "security_scan", "coworking")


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


def public_relay_posts():
    """Eligible human posts/replies from trusted public rooms with no author or moderation retraction."""
    from django.db.models import Exists, OuterRef, TextField
    from django.db.models.functions import Cast
    from django.db.models.fields.json import KeyTextTransform
    from ...access import channels

    model = _receipt_model()
    public_rooms = [room for room in channels().values() if room]
    invalidations = model.objects.filter(community=_scope(), origin="relay", kind="invalidation").exclude(
        status="ineligible").annotate(original=Cast(KeyTextTransform("source_id", "source"), TextField()),
                                      original_room=Cast(KeyTextTransform("channel_id", "source"), TextField()))
    authored = invalidations.filter(original=OuterRef("event_id"), actor_id=OuterRef("actor_id"),
                                    metadata__deletion_kind=5)
    moderated = invalidations.filter(original=OuterRef("event_id"), original_room=OuterRef("room"),
                                     metadata__deletion_kind=9005)
    return (model.objects.filter(community=_scope(), origin="relay", kind__in=("post", "reply"),
                                 actor__isnull=False, status__in=("recorded", "processed"))
            .annotate(room=Cast(KeyTextTransform("channel_id", "source"), TextField()),
                      event_id=Cast(KeyTextTransform("source_id", "source"), TextField()))
            .filter(room__in=public_rooms, event_id__isnull=False).exclude(event_id="")
            .exclude(Q(metadata__invalidated=True) & Q(metadata__invalidated__isnull=False))
            .exclude(Q(metadata__service_account=True) & Q(metadata__service_account__isnull=False))
            .filter(~Exists(authored), ~Exists(moderated)))


def public_activity_posts():
    """Dated public member activity from the current native and Slack collection epochs."""
    from .. import relay_facts, slack_facts
    from .chat import either_provider

    return either_provider(relay_facts.public_room_posts(), slack_facts.slack_public_posts())


def public_activity_enabled():
    from ..slack_facts import enabled
    from .chat import native_configured

    return native_configured() or enabled()


def _activity_members(account_ids):
    """Resolve the bounded page and include both verified source accounts for each person."""
    from django.utils import timezone
    from core.models import SlackFounderAccountLink
    from ..member_identity import badge_member_ids

    ids = {uid for uid in account_ids if uid is not None}
    pairs = SlackFounderAccountLink.objects.filter(
        Q(slack_user_id__in=ids) | Q(founder_user_id__in=ids), verified_at__lte=timezone.now(),
    ).values_list("slack_user_id", "founder_user_id")
    return badge_member_ids(ids | {uid for pair in pairs for uid in pair})


class MemberAnniversary(Rule):
    """``member.anniversary`` (state rule): each year since the member first took part, while still active.

    The anchor is the earliest of the first approved introduction, the first
    verified device and the first check-in (never ``date_joined``). Tier N
    needs at least one dated activity (a receipt, a check-in or a verified
    device) in the 12 months before the Nth anniversary. Each run scans up to
    ``row_cap`` members in pk order from the stored pointer, wrapping around.
    """

    id = "community.member_anniversary"
    version = 4
    badge_ids = ("member.anniversary",)
    kind = "state"

    def source_model(self):
        from django.contrib.auth import get_user_model

        return get_user_model()

    def shadow_source_status(self, until):
        from .chat import public_feed_status

        return public_feed_status("community.regular", until, legacy=True)

    def _anchors(self, members, until):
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
            for account_id, first in (query.filter(**{f"{user_field}__in": list(members), f"{ts}__lt": until})
                                   .values(user_field).annotate(first=Min(ts)).order_by(user_field)
                                   .values_list(user_field, "first")[:len(members)]):
                user_id = members[account_id]
                if first is not None and (user_id not in anchors or first < anchors[user_id]):
                    anchors[user_id] = first
        return anchors

    @staticmethod
    def _birthday(start, years):
        try:
            return start.replace(year=start.year + years)
        except ValueError:  # A 29 February anchor in a non-leap year.
            return start.replace(year=start.year + years, day=28)

    def _active_anniversaries(self, windows, members):
        """Check exact local dates in [previous birthday, anniversary) using attributable human activity."""
        from django.db.models.functions import TruncDate
        from community_chat.models import CommunityChatDevice
        from ...models import VolunteerAttendance

        matched = set()
        if not windows:
            return matched
        first = min(start for entries in windows.values() for _, start, _ in entries)
        last = max(day for entries in windows.values() for _, _, day in entries)
        since = datetime.combine(first, time.min, tzinfo=MELBOURNE)
        until = datetime.combine(last, time.min, tzinfo=MELBOURNE)
        reads = (
            (_recognition_model().objects.filter(community=_scope(), status="approved"), "user_id", "occurred_at"),
            (public_relay_posts(), "actor_id", "occurred_at"),
            (VolunteerAttendance.objects.filter(community=_scope()), "user_id", "checked_in_at"),
            (CommunityChatDevice.objects.filter(status="verified"), "user_id", "verified_at"),
        )
        if public_activity_enabled():
            reads += ((public_activity_posts(), "actor_id", "occurred_at"),)
        for query, user_field, ts in reads:
            dates = (query.filter(**{f"{user_field}__in": [uid for uid, member in members.items() if member in windows], f"{ts}__gte": since, f"{ts}__lt": until})
                     .annotate(activity_day=TruncDate(ts, tzinfo=MELBOURNE)).order_by()
                     .values_list(user_field, "activity_day").distinct())
            for account_id, activity_day in dates.iterator(chunk_size=500):
                user_id = members[account_id]
                for years, start, day in windows[user_id]:
                    if start <= activity_day < day:
                        matched.add((user_id, years))
        return matched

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
        page_ids = set(user_ids)
        members = {uid: owner for uid, owner in _activity_members(page_ids).items() if owner in page_ids}
        anchors = self._anchors(members, until)
        today = local_date(until - timedelta(microseconds=1))
        windows = {}
        for user_id, at in anchors.items():
            start = local_date(at)
            for years in tiers("member.anniversary"):
                day = self._birthday(start, years)
                if day > today:
                    break
                windows.setdefault(user_id, []).append((years, self._birthday(start, years - 1), day))
        matched = self._active_anniversaries(windows, members)
        hits = []
        for user_id, years in sorted(matched):
            day = self._birthday(local_date(anchors[user_id]), years)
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


class ChatDays(CountRule):
    """Distinct public, human message days. Cursor on capture; award on the source day."""

    id = "community.chat_days"
    version = 4
    tiered_badge = "community.regular"

    def _slack(self):
        from django.conf import settings
        from django.db.models import Exists, OuterRef, Subquery
        from django.db.models.functions import Coalesce, Greatest
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        from django.db.models.fields.json import KT
        from crm.engagement_sources import SLACK_USER, _public_channel
        from integrations.models import (
            CommunityBridgeChannel, CommunityBridgeIdentityLink, CommunityBridgeMessageLink, CommunityBridgeReceipt,
        )

        workspace = getattr(settings, "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID", "")
        channels = CommunityBridgeChannel.objects.filter(
            slack_workspace_id=workspace, slack_channel_id__startswith="C", audience="community",
            slack_visibility="public", slack_deleted=False,
        ).values("pk", "slack_visibility", "slack_deleted", "slack_channel_name", "pilot_settings")
        public_ids = [row["pk"] for row in channels if _public_channel(row)] if workspace else []
        links = CommunityBridgeIdentityLink.objects.filter(
            slack_workspace_id=workspace, slack_user_id=OuterRef("source_author_id"), user_id__isnull=False,
            verified_at__isnull=False, revoked_at__isnull=True,
        )
        if workspace and workspace == getattr(settings, "COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID", ""):
            # The direct Slack login and verified bridge binding must describe the same person.
            links = links.annotate(direct=Subquery(get_user_model().objects.filter(
                slack_id=OuterRef("slack_user_id"),
            ).values("pk")[:1])).filter(
                Q(direct__isnull=True) | Q(direct=F("user_id")) |
                Q(direct=F("user__slack_founder_account_link__founder_user_id"),
                  user__slack_founder_account_link__verified_at__lte=timezone.now()) |
                Q(direct=F("user__founder_slack_account_link__slack_user_id"),
                  user__founder_slack_account_link__verified_at__lte=timezone.now())
            )
        links = links.annotate(linked_at=Greatest(
            "verified_at", Coalesce("user__slack_founder_account_link__verified_at", "verified_at"),
            Coalesce("user__founder_slack_account_link__verified_at", "verified_at"),
        ))
        # Legacy bridge links can outlive their raw Slack event. Only the
        # matching message attests human authorship and internal public scope.
        receipts = (CommunityBridgeReceipt.objects.filter(
            platform="slack", channel_id=OuterRef("channel_id"), source_channel_id=OuterRef("source_channel_id"),
            source_message_id=OuterRef("source_message_id"), payload__event__type="message",
            payload__event__channel_type="channel", payload__is_ext_shared_channel=False,
        ).annotate(receipt_room=KT("payload__event__channel"), original_author=KT("payload__event__user"),
                   edited_author=KT("payload__event__message__user"), original_ts=KT("payload__event__ts"),
                   edited_ts=KT("payload__event__message__ts")).filter(receipt_room=OuterRef("source_channel_id")))
        human, bot = Q(), Q()
        for prefix, author_key, ts_key, shape in (
            ("payload__event__", "original_author", "original_ts",
             ~Q(payload__event__subtype="message_changed") | Q(payload__event__subtype__isnull=True)),
            ("payload__event__message__", "edited_author", "edited_ts", Q(payload__event__subtype="message_changed")),
        ):
            author = Q(**{author_key: OuterRef("source_author_id"), ts_key: OuterRef("source_message_id")}) & shape
            subtype = Q(**{prefix + "subtype__isnull": True}) | Q(**{prefix + "subtype__in": ("", "thread_broadcast", "file_share")})
            human |= author & subtype & Q(**{prefix + "bot_id__isnull": True, prefix + "bot_profile__isnull": True})
            bot |= author & (Q(**{prefix + "bot_id__isnull": False}) | Q(**{prefix + "bot_profile__isnull": False})
                             | Q(**{prefix + "subtype": "bot_message"}))
        return (CommunityBridgeMessageLink.objects.filter(
            channel_id__in=public_ids, source_platform="slack", source_deleted_at__isnull=True,
            source_channel_id=F("channel__slack_channel_id"), source_author_id__regex=SLACK_USER.pattern,
            source_payload__delivery_type__in=("create", "edit"),
        ).exclude(source_author_id=getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", "") or "")
                .filter(Exists(links), Exists(receipts.filter(human)), ~Exists(receipts.filter(bot)))
                .annotate(member=Subquery(links.values("user_id")[:1]),
                          captured=Greatest("created_at", Subquery(links.values("linked_at")[:1]))))

    def _legacy_relay(self):
        from django.db.models.functions import Coalesce, Greatest

        return public_relay_posts().annotate(captured=Greatest(
            "occurred_at", Coalesce("actor__slack_founder_account_link__verified_at", "occurred_at"),
            Coalesce("actor__founder_slack_account_link__verified_at", "occurred_at"),
        ))

    def sources(self):
        from integrations.models import CommunityBridgeMessageLink

        sources = (
            Source("integrations.communitybridgemessagelink", lambda: CommunityBridgeMessageLink, self._slack,
                   ts="captured", user="member", extra=("source_message_id",)),
            Source("volunteer.sourcereceipt", _receipt_model, self._legacy_relay, ts="captured", user="actor_id",
                   extra=("occurred_at",)),
        )
        if public_activity_enabled():
            sources += (Source("public.post", _receipt_model, public_activity_posts, ts="updated_at",
                               user="actor_id", extra=("occurred_at",)),)
        return sources

    def shadow_source_status(self, until):
        from .chat import public_feed_status

        return public_feed_status(self.tiered_badge, until, legacy=True)

    @staticmethod
    def _occurrence(source, row):
        from crm.engagement_sources import slack_message_time

        if "source_message_id" in row:
            return slack_message_time(row["source_message_id"])
        return row.get("occurred_at", row[source.ts])

    @staticmethod
    def _remember(days, source, row, at, top):
        day = local_date(at)
        fact = (at, f"{source.tag}:{row['pk']}")
        if day in days:
            days[day] = min(days[day], fact)
        elif len(days) < top:
            days[day] = fact
        elif day < max(days):
            del days[max(days)]
            days[day] = fact

    def stale_qualifications(self, items):
        """Recheck the reviewed threshold and earned date against still-public activity."""
        days = {member: {} for member, *_ in items}
        members = {uid: owner for uid, owner in _activity_members(days).items() if owner in days}
        top = self.top()
        for source in self.sources():
            query = source.query().filter(**{f"{source.user}__in": list(members)})
            for row in keyset_values(query, (source.user, source.ts, *source.extra)):
                at = self._occurrence(source, row)
                if at is not None:
                    self._remember(days[members[row[source.user]]], source, row, at, top)
        stale = set()
        thresholds = {tier for _, _, tier in self.targets()}
        for member, badge, tier, ref, earned in items:
            ordered = sorted(days[member].values())
            if tier not in thresholds or len(ordered) < tier:
                stale.add((member, badge, tier))
                continue
            at, current_ref = ordered[tier - 1]
            if local_date(at) != earned or current_ref != ref:
                stale.add((member, badge, tier))
        return stale

    def scan(self, *, after, until, limit):
        rows, cursor, more = self.page_rows(after=after, until=until, limit=limit)
        if not rows:
            return [], cursor, more
        members = _activity_members({row["user_id"] for row in rows})
        users = set(members.values())
        # Compare distinct-day counts before and through the captured page. A
        # December import of an October post can cross an October threshold.
        # Keep only the earliest N source days per user (N <= 100).
        before = {user: set() for user in users}
        days = {user: {} for user in users}
        top = self.top()
        last = (rows[-1]["ts"], rows[-1]["source"].tag, rows[-1]["pk"])
        for source in self.sources():
            query = source.query().filter(**{f"{source.user}__in": list(members), f"{source.ts}__lte": last[0]})
            previous = None
            if after is not None and after[1] is not None:
                tag, _, raw_id = str(after[1]).partition(":")
                previous = (after[0], tag, source.model()._meta.pk.to_python(raw_id) if source.tag == tag else None)
            for row in keyset_values(query, (source.user, source.ts, *source.extra)):
                key = (row[source.ts], source.tag, row["pk"])
                if key > last:
                    continue
                at = self._occurrence(source, row)
                if at is None or at >= until:
                    continue
                user = members[row[source.user]]
                day = local_date(at)
                if after is not None and (key[0] < after[0] or previous is not None and key <= previous):
                    if len(before[user]) < top:
                        before[user].add(day)
                self._remember(days[user], source, row, at, top)
        hits = []
        for user in sorted(users):
            ordered = sorted(days[user].values())
            for badge, threshold, tier in self.targets():
                if len(before[user]) < threshold <= len(ordered):
                    at, ref = ordered[threshold - 1]
                    hits.append(Hit(user, badge, tier, at, ref, reason_for(badge, tier)))
        return hits, cursor, more


class BoostedPosts(ReversibleCountRule):
    """Distinct thread roots across both transports, independent of recipient aliases or credit rows."""

    id = "community.boosts_distinct_posts"
    version = 2
    tiered_badge = "community.boost"
    reason_code = "boost_undone"

    @staticmethod
    def slack_root(key):
        from django.db.models import Value
        from django.db.models.functions import StrIndex, Substr

        # link_love:<channel>:<timestamp>:<Slack user or profile:UUID>
        after_prefix = Substr(key, len("link_love:") + 1)
        channel_length = StrIndex(after_prefix, Value(":"))
        from_timestamp = Substr(after_prefix, channel_length + 1)
        root_length = len("link_love:") + channel_length + StrIndex(from_timestamp, Value(":")) - 1
        return Substr(key, 1, root_length)

    def _ledger(self):
        from roo.system_rewards import program_boost_ledgers
        return (program_boost_ledgers().filter(idempotency_key__startswith="link_love:", service_refunds__isnull=True)
                .annotate(boost_root=self.slack_root("idempotency_key")))

    def _native(self):
        from django.conf import settings
        from django.db.models import Case, CharField, OuterRef, Subquery, Value, When
        from django.db.models.fields.json import KeyTextTransform
        from django.db.models.functions import Coalesce, Concat
        from integrations.models import CommunityBridgeMessageLink

        channel = getattr(settings, "ROO_LINK_LOVE_SLACK_CHANNEL_ID", "C09BQAWJ66R")
        links = CommunityBridgeMessageLink.objects.filter(
            channel__slack_workspace_id=settings.COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID,
            channel__slack_channel_id=channel, channel__audience="community", channel__slack_visibility="public",
            source_parent_message_id="",
        )
        slack = links.filter(source_platform="slack", source_channel_id=channel, destination_platform="buzz",
                             destination_message_id=OuterRef("root_id")).order_by("pk")
        buzz = links.filter(source_platform="buzz", destination_platform="slack", destination_channel_id=channel,
                            source_message_id=OuterRef("root_id")).order_by("pk")
        prefix = Value(f"link_love:{channel}:")
        return (_recognitions("boost_startup").annotate(root_id=KeyTextTransform("source_id", "source"))
                .annotate(slack_ts=Coalesce(Subquery(slack.values("source_message_id")[:1]),
                                            Subquery(buzz.values("destination_message_id")[:1])))
                .annotate(boost_root=Case(
                    When(ledger__idempotency_key__startswith=f"link_love:{channel}:",
                         then=self.slack_root("ledger__idempotency_key")),
                    When(slack_ts__isnull=False, then=Concat(prefix, F("slack_ts"))),
                    default=F("outcome_key"), output_field=CharField(),
                )))

    def sources(self):
        return (
            Source("roo.ledger", _ledger_model, self._ledger, ts="created_at", user="user_id", unit="boost_root"),
            Source("volunteer.recognition", _recognition_model, self._native,
                   ts="occurred_at", user="user_id", unit="boost_root"),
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

    A ``MemberPhotoChoice`` row is written only when the member changes their
    photo through the account profile (B10a); a photo copied from Slack never
    sets it. The bio is undated, so the badge is dated when first noticed.
    Not reversible.
    """

    id = "community.profile_complete"
    version = 2
    badge_ids = ("profile.complete",)
    fields = ("pk",)

    def source_model(self):
        from django.contrib.auth import get_user_model

        return get_user_model()

    def qualifying(self):
        from django.db.models.functions import Length, Trim

        return (self.source_model().objects.filter(member_photo_choice__isnull=False, about__isnull=False)
                .exclude(avatar_url__isnull=True).exclude(avatar_url="")
                .annotate(about_length=Length(Trim("about"))).filter(about_length__gte=PROFILE_ABOUT_MIN))

    def hit_for(self, row, noticed):
        return Hit(row["pk"], "profile.complete", None, noticed, f"core.user:{row['pk']}",
                   reason_for("profile.complete"), noticed=True)


RULES = (
    IntroApproved(), MemberOnboarded(), AppInstalled(), AccountLinked(), MemberAnniversary(), HelpfulAnswers(),
    ChatDays(), BoostedPosts(), CoworkingDays(), MeetingRoomUsed(), RooPurchased(), RewardFulfilled(),
    MerchFulfilled(), WardrobeSpend(), ArcadeRoundRevealed(), ArcadeTopPrize(), ProfileComplete(),
)
