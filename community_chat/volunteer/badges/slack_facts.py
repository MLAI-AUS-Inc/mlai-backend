"""Metadata-only facts from the pinned Slack workspace. No message bodies are stored."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from django.conf import settings
from django.db import transaction
from django.db.models import CharField, Exists, Min, OuterRef
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone

from ..access import community_id
from ..models import BadgeRuleState, VolunteerSourceReceipt
from .member_identity import canonical_badge_member
from .public_room_scope import BadgePublicRoomScope

RAW = "slack_badge_fact"
QUALIFIED = "slack_badge_qualified"
SUPPORTED = {"chat.thread", "chat.channel"}
CHANNEL = re.compile(r"C[A-Z0-9]{2,23}\Z")
USER = re.compile(r"[UW][A-Z0-9]{2,23}\Z")
TS = re.compile(r"([1-9][0-9]{8,10})\.([0-9]{6})\Z")
SHARING = (
    "is_shared",
    "is_org_shared",
    "is_ext_shared",
    "is_ext_ws_shared",
    "is_external_shared",
    "is_ext_shared_channel",
    "is_pending_ext_shared",
    "pending_shared",
    "pending_connected_team_ids",
)


def enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGE_SLACK_ENABLED", False))


def workspace():
    return str(getattr(settings, "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID", "") or "")


def scopes():
    return BadgePublicRoomScope.objects.filter(
        community=community_id(), provider="slack", workspace=workspace()
    )


def active_rooms():
    return (
        scopes()
        .exclude(room_id="")
        .filter(
            public_from__isnull=False,
            withdrawn_at__isnull=True,
            state__member=True,
            observed_at__gte=timezone.now() - timedelta(hours=26),
        )
    )


def stamp(value):
    match = TS.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return None
    return datetime.fromtimestamp(int(match[1]), tz=UTC).replace(
        microsecond=int(match[2])
    )


def source_ts(at):
    return f"{int(at.timestamp())}.{at.microsecond:06d}"


def is_internal_room(obj, team, *, channel=None):
    """Require a positive public, active Slack conversations object and one workspace."""
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("id"), str)
        and bool(CHANNEL.fullmatch(obj["id"]))
        and (channel is None or channel == obj["id"])
        and obj.get("is_channel") is True
        and obj.get("is_private") is False
        and obj.get("is_archived") is False
        and obj.get("is_ext_shared") is False
        and obj.get("is_shared") is False
        and not any(
            obj.get(f) for f in (*SHARING, "is_im", "is_mpim", "is_group", "is_file")
        )
        and obj.get("context_team_id", team) == team
        and all(value == team for value in obj.get("shared_team_ids", []) or [])
    )


def current_sources(origin):
    records = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=origin, status="recorded"
    )
    if not enabled() or not workspace():
        return records.none()
    return records.annotate(
        slack_epoch=Cast(KT("source__scope_token"), CharField())
    ).filter(slack_epoch__in=active_rooms().values("scope_token"))


def slack_qualifying(badge):
    return (
        current_sources(QUALIFIED).filter(kind=badge)
        if badge in SUPPORTED
        else VolunteerSourceReceipt.objects.none()
    )


def slack_retained(badge):
    """Existing award support during provider, configuration or membership outages."""
    if badge not in SUPPORTED:
        return VolunteerSourceReceipt.objects.none()
    receipts = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=QUALIFIED, kind=badge, status="recorded"
    )
    epochs = (
        BadgePublicRoomScope.objects.filter(
            community=community_id(),
            provider="slack",
            public_from__isnull=False,
            withdrawn_at__isnull=True,
        )
        .exclude(room_id="")
        .values("scope_token")
    )
    return receipts.annotate(
        slack_epoch=Cast(KT("source__scope_token"), CharField())
    ).filter(slack_epoch__in=epochs)


def slack_public_posts():
    return current_sources(RAW).filter(kind__in=("post", "reply"))


def slack_feed_status(badge, until):
    from .state import start_of_local_day

    if not enabled() or badge not in SUPPORTED | {"community.regular"}:
        return "disabled"
    tracker = scopes().filter(room_id="").first()
    if not tracker or not tracker.covered_through:
        return "unconfigured"
    if tracker.covered_through < max(until, timezone.now() - timedelta(hours=26)):
        return "waiting"
    rooms = (
        scopes()
        .exclude(room_id="")
        .filter(
            withdrawn_at__isnull=True,
            public_from__lte=start_of_local_day(until - timedelta(microseconds=1)),
        )
    )
    if not rooms.exists():
        return "unconfigured"
    ready = rooms.filter(
        observed_at__gte=timezone.now() - timedelta(hours=26),
        covered_through__gte=until,
        state__member=True,
    )
    return "waiting" if rooms.exclude(pk__in=ready.values("pk")).exists() else "ready"


def digest(*parts):
    return sha256("\0".join(map(str, parts)).encode()).hexdigest()


def _actor(uid, at):
    """Only an active, unambiguous canonical account in this exact workspace."""
    from django.contrib.auth import get_user_model

    from integrations.models import CommunityBridgeIdentityLink

    if (
        not isinstance(uid, str)
        or not USER.fullmatch(uid)
        or uid == getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", "")
    ):
        return None
    links = CommunityBridgeIdentityLink.objects.filter(
        slack_workspace_id=workspace(),
        slack_user_id=uid,
        verified_at__isnull=False,
        user_id__isnull=False,
    )
    candidates = set(
        links.filter(revoked_at__isnull=True).values_list("user_id", flat=True)
    )
    # A direct identity belongs to this single workspace. Check disabled
    # candidates as well so an unrelated active link cannot override them.
    if workspace() == getattr(settings, "COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID", ""):
        candidates.update(
            get_user_model().objects.filter(slack_id=uid).values_list("pk", flat=True)
        )
    if not candidates:
        return None
    # Reconcile delayed evidence using today's proven person. If there is
    # evidence that someone ELSE owned this source at the time, refuse it.
    candidates.update(
        links.filter(verified_at__lte=at, revoked_at__gte=at).values_list(
            "user_id", flat=True
        )
    )
    return canonical_badge_member(candidates)


def _raw(room):
    return VolunteerSourceReceipt.objects.filter(
        community=room.community,
        origin=RAW,
        status="recorded",
        source__scope_token=room.scope_token,
    )


def _qualify(room, badge, subject, member, at):
    key = "slack-qual:" + digest(room.scope_token, badge, subject)
    rows = VolunteerSourceReceipt.objects.filter(
        community=room.community, source_key=key
    )
    if member is None:
        rows.filter(status="recorded").update(
            status="withdrawn", updated_at=timezone.now()
        )
        return
    data = {
        "scope_token": room.scope_token,
        "workspace": room.workspace,
        "channel_id": room.room_id,
        "subject_id": subject,
    }
    existing = rows.first()
    if existing and (existing.actor_id, existing.occurred_at, existing.status) == (
        member,
        at,
        "recorded",
    ):
        return
    VolunteerSourceReceipt.objects.update_or_create(
        community=room.community,
        source_key=key,
        defaults={
            "origin": QUALIFIED,
            "kind": badge,
            "actor_id": member,
            "occurred_at": at,
            "status": "recorded",
            "source": data,
        },
    )


def recompute(room, subject):
    raw = _raw(room)
    if subject:
        thread = raw.filter(source__subject_id=subject)
        parent = thread.filter(kind="post").first()
        result = []
        if parent:
            result = list(
                thread.filter(kind="reply", occurred_at__gte=parent.occurred_at)
                .exclude(actor_id=parent.actor_id)
                .values("actor_id")
                .annotate(at=Min("occurred_at"))
                .order_by("at", "actor_id")
                .values_list("at", flat=True)[:3]
            )
        _qualify(
            room,
            "chat.thread",
            subject,
            parent.actor_id if len(result) == 3 else None,
            result[-1] if len(result) == 3 else None,
        )
    creation = raw.filter(kind="channel_create").order_by("occurred_at").first()
    if not creation:
        _qualify(room, "chat.channel", room.room_id, None, None)
        return
    end = creation.occurred_at + timedelta(days=30)
    joins = raw.filter(
        kind="channel_join", occurred_at__range=(creation.occurred_at, end)
    ).exclude(actor_id=creation.actor_id)
    fifth = list(
        joins.values("actor_id")
        .annotate(at=Min("occurred_at"))
        .order_by("at", "actor_id")
        .values_list("at", flat=True)[:5]
    )
    posts = raw.filter(
        kind__in=("post", "reply"), occurred_at__range=(creation.occurred_at, end)
    )
    third = list(
        posts.filter(
            Exists(
                joins.filter(
                    actor_id=OuterRef("actor_id"),
                    occurred_at__lte=OuterRef("occurred_at"),
                )
            )
        )
        .values("actor_id")
        .annotate(at=Min("occurred_at"))
        .order_by("at", "actor_id")
        .values_list("at", flat=True)[:3]
    )
    ready = len(fifth) == 5 and len(third) == 3
    _qualify(
        room,
        "chat.channel",
        room.room_id,
        creation.actor_id if ready else None,
        max(fifth[-1], third[-1]) if ready else None,
    )


def deletion_key(room, ts):
    return "slack.del." + digest(room.workspace, room.room_id, ts)[:48]


def delete_message(room, ts, observed):
    if not stamp(ts):
        return
    BadgeRuleState.objects.get_or_create(
        community=room.community,
        rule_id=deletion_key(room, ts),
        defaults={"rule_version": 1, "initialised_at": observed, "cursor_at": observed},
    )
    rows = _raw(room).filter(source__event_ts=ts, kind__in=("post", "reply"))
    subjects = list(
        rows.annotate(subject=Cast(KT("source__subject_id"), CharField())).values_list(
            "subject", flat=True
        )
    )
    rows.update(status="withdrawn", updated_at=timezone.now())
    for subject in set(subjects):
        recompute(room, subject)


def record(room, kind, uid, ts, subject, *, observed, scan=None):
    at = stamp(ts)
    if (
        not room.public_from
        or room.withdrawn_at
        or not at
        or at < room.public_from
        or at > observed
    ):
        return
    if (
        kind in ("reply", "post")
        and BadgeRuleState.objects.filter(
            community=room.community, rule_id=deletion_key(room, ts)
        ).exists()
    ):
        return
    if kind in ("post", "reply"):
        from integrations.models import CommunityBridgeMessageLink

        if CommunityBridgeMessageLink.objects.filter(
            channel__slack_workspace_id=room.workspace,
            source_platform="buzz",
            destination_platform="slack",
            destination_channel_id=room.room_id,
            destination_message_id=ts,
        ).exists():
            return
    if not isinstance(uid, str) or not USER.fullmatch(uid):
        return
    actor = _actor(uid, at)
    key = "slack-fact:" + digest(room.scope_token, kind, ts, uid)
    if actor is None:
        existing = VolunteerSourceReceipt.objects.filter(
            community=room.community, source_key=key, origin=RAW
        ).first()
        if existing and _align_actor(existing, None):
            recompute(room, subject if kind in ("post", "reply") else None)
        return
    receipt, created = VolunteerSourceReceipt.objects.get_or_create(
        community=room.community,
        source_key=key,
        defaults={
            "origin": RAW,
            "kind": kind,
            "actor_id": actor,
            "occurred_at": at,
            "status": "recorded",
            "source": {
                "scope_token": room.scope_token,
                "workspace": room.workspace,
                "channel_id": room.room_id,
                "event_ts": ts,
                "subject_id": subject,
            },
        },
    )
    if scan and receipt.metadata != {"scan": scan}:
        VolunteerSourceReceipt.objects.filter(pk=receipt.pk).update(
            metadata={"scan": scan}
        )
    changed = created or _align_actor(receipt, actor)
    if changed:
        recompute(room, subject if kind in ("post", "reply") else None)
        if receipt.status == "recorded":
            # Either transaction that commits last can repair an alias observed
            # concurrently with the verified link. Acquire no account locks
            # while holding the source-room lock.
            transaction.on_commit(lambda: _repair_concurrent_link(actor), robust=True)


def _align_actor(receipt, actor):
    """Allow a stored witness to move only between its verified account aliases."""
    status = receipt.status
    if status not in ("recorded", "unresolved"):
        return False
    if (
        actor
        and actor != receipt.actor_id
        and canonical_badge_member({actor, receipt.actor_id}) != actor
    ):
        actor = None
    next_status = "recorded" if actor else "unresolved"
    if next_status == status and (not actor or receipt.actor_id == actor):
        return False
    receipt.status = next_status
    if actor:
        receipt.actor_id = actor
    receipt.save(update_fields=("actor", "status", "updated_at"))
    return True


def _repair_concurrent_link(actor):
    from core.models import SlackFounderAccountLink

    founder = (
        SlackFounderAccountLink.objects.filter(
            slack_user_id=actor, verified_at__lte=timezone.now()
        )
        .values_list("founder_user_id", flat=True)
        .first()
    )
    if founder:
        rebind_linked_slack_member(actor, founder)


@transaction.atomic
def rebind_linked_slack_member(slack_user_id, founder_user_id):
    """Reconsider existing Slack witnesses upon a newly proven two-account link."""
    from core.models import SlackFounderAccountLink

    pair = SlackFounderAccountLink.objects.filter(
        slack_user_id=slack_user_id,
        founder_user_id=founder_user_id,
        verified_at__lte=timezone.now(),
    )
    uid = pair.values_list("slack_user__slack_id", flat=True).first()
    if not uid or not USER.fullmatch(uid):
        return
    raws = VolunteerSourceReceipt.objects.filter(
        community=community_id(),
        origin=RAW,
        actor_id=slack_user_id,
        status__in=("recorded", "unresolved"),
        source__workspace=workspace(),
    )
    epochs = raws.annotate(epoch=Cast(KT("source__scope_token"), CharField())).values(
        "epoch"
    )
    for room in (
        scopes()
        .filter(scope_token__in=epochs, withdrawn_at__isnull=True)
        .select_for_update()
        .order_by("pk")
    ):
        affected = raws.filter(source__scope_token=room.scope_token)
        last = None
        while True:
            batch = list(
                (affected.filter(pk__gt=last) if last else affected).order_by("pk")[
                    :100
                ]
            )
            if not batch:
                break
            subjects = set()
            for item in batch:
                event_ts = item.source.get("event_ts")
                if item.source_key != "slack-fact:" + digest(
                    room.scope_token, item.kind, event_ts, uid
                ):
                    continue
                actor = _actor(uid, item.occurred_at)
                if _align_actor(item, actor if actor == founder_user_id else None):
                    subjects.add(
                        item.source.get("subject_id")
                        if item.kind in ("post", "reply")
                        else None
                    )
            for subject in subjects:
                recompute(room, subject)
            last = batch[-1].pk


def message(room, event, observed, *, scan=None):
    subtype = event.get("subtype")
    if (
        event.get("type") != "message"
        or event.get("hidden")
        or event.get("bot_id")
        or event.get("bot_profile")
        or event.get("app_id")
        or event.get("team", room.workspace) != room.workspace
        or event.get("source_team", room.workspace) != room.workspace
    ):
        return
    ts = event.get("ts")
    if subtype == "channel_join":
        record(
            room, "channel_join", event.get("user"), ts, room.room_id, observed=observed
        )
    elif subtype in (None, "", "thread_broadcast") and stamp(ts):
        parent = event.get("thread_ts", ts)
        if stamp(parent) and stamp(parent) <= stamp(ts):
            record(
                room,
                "post" if parent == ts else "reply",
                event.get("user"),
                ts,
                parent,
                observed=observed,
                scan=scan,
            )


def withdraw(room, at, reason):
    if room.withdrawn_at and room.withdrawn_at >= at:
        return
    if room.scope_token:
        VolunteerSourceReceipt.objects.filter(
            community=room.community,
            origin__in=(RAW, QUALIFIED),
            source__scope_token=room.scope_token,
            status="recorded",
        ).update(status="withdrawn", updated_at=timezone.now())
    room.withdrawn_at = at
    room.covered_through = None
    room.next_scan_at = None
    room.state = {"reason": reason}
    room.save()


def slack_rows(member):
    return VolunteerSourceReceipt.objects.filter(
        origin__in=(RAW, QUALIFIED), actor_id=member
    )


@transaction.atomic
def reconcile_account_evidence(source_id, *, target_id=None, erase=None):
    rows = slack_rows(source_id)
    removed = 0
    # Serialize identity changes with room scans. A distinct response that merges
    # into its parent or another responder must stop counting toward thresholds.
    affected_tokens = (
        rows.filter(origin=RAW)
        .annotate(epoch=Cast(KT("source__scope_token"), CharField()))
        .values("epoch")
    )
    rooms = BadgePublicRoomScope.objects.filter(
        provider="slack", scope_token__in=affected_tokens
    )
    for room in rooms.select_for_update().order_by("pk").iterator(chunk_size=100):
        affected = rows.filter(
            community=room.community, origin=RAW, source__scope_token=room.scope_token
        )
        while batch := list(
            affected.annotate(subject=Cast(KT("source__subject_id"), CharField()))
            .order_by("pk")
            .values_list("pk", "kind", "subject")[:200]
        ):
            part = affected.filter(pk__in=[pk for pk, _, _ in batch])
            if target_id is None:
                removed += erase(part)
            else:
                part.update(actor_id=target_id)
            if room.public_from and not room.withdrawn_at:
                subjects = {
                    subject for _, kind, subject in batch if kind in ("post", "reply")
                }
                for subject in subjects or {None}:
                    recompute(room, subject)
    # Includes retired epochs, qualified sources and workspaces no longer enrolled.
    if target_id is None:
        while batch := list(rows.order_by("pk").values_list("pk", flat=True)[:200]):
            removed += erase(rows.filter(pk__in=batch))
    else:
        rows.update(actor_id=target_id)
    return removed
