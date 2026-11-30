"""Workspace service discovery, signed Slack callbacks and resumable public evidence reads."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import CharField, Q
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from slack_sdk.errors import SlackApiError, SlackRequestError

from integrations.services.community_bridge.slack import SlackBridgeClient
from integrations.services.message_sync.scheduler import BudgetDeferred

from . import slack_facts as facts
from .state import start_of_local_day

DIRECTORY_INTERVAL = timedelta(hours=6)
HISTORY_INTERVAL = timedelta(hours=12)
HISTORY_OVERLAP = timedelta(hours=36)
LEASE = timedelta(minutes=2)
PAGE_SIZE = 100


def _bot(client):
    token = getattr(settings, "SLACK_BRIDGE_BOT_TOKEN", "")
    team = facts.workspace()
    if not token or not team or not getattr(settings, "MESSAGE_SYNC_SLACK_APP_ID", ""):
        return False
    expected = getattr(settings, "SLACK_BRIDGE_BOT_USER_ID", "")
    key = (
        "badge-slack-auth:"
        + sha256(
            "\0".join(
                (team, expected or "", settings.MESSAGE_SYNC_SLACK_APP_ID, token)
            ).encode()
        ).hexdigest()
    )
    if cache.get(key) is True:
        return True
    who = client.auth_test()
    if who.get("ok") is not True or who.get("team_id") != team or not who.get("bot_id"):
        return False
    if expected and who.get("user_id") != expected:
        return False
    cache.set(key, True, timeout=600)
    return True


def _room(room_id):
    return (
        facts.scopes()
        .select_for_update()
        .get_or_create(
            community=facts.community_id(),
            provider="slack",
            workspace=facts.workspace(),
            room_id=room_id,
        )[0]
    )


def _observe(obj, now, sweep, *, allow_birth=True):
    channel = obj.get("id")
    if not isinstance(channel, str) or not facts.CHANNEL.fullmatch(channel):
        return
    row = _room(channel)
    if (row.observed_at and row.observed_at > now) or (
        row.withdrawn_at and row.withdrawn_at >= now
    ):
        return
    row.seen_at = max(sweep, row.seen_at) if row.seen_at else sweep
    if not facts.is_internal_room(obj, row.workspace):
        facts.withdraw(row, now, "closed")
        return
    if (
        row.public_from
        and not row.withdrawn_at
        and row.observed_at
        and row.observed_at < now - timedelta(hours=26)
    ):
        # A provider outage is not a privacy change. Keep proven earlier actions,
        # restart the readable interval at this positive observation, and never
        # infer actions from the gap between the two.
        row.public_from = now
        row.covered_through = None
        row.state = {}
        row.next_scan_at = now
    prior_close = row.withdrawn_at
    starting = not row.public_from or bool(prior_close)
    if starting:
        row.binding = {}
        birth = row.state.get("birth") if not prior_close and allow_birth else None
        row.scope_token = "slack-" + uuid4().hex
        row.public_from = now
        row.withdrawn_at = None
        row.covered_through = None
        row.state = {"member": obj.get("is_member") is True}
        row.room_kind = "stream"
        row.next_scan_at = now
        if (
            birth
            and type(obj.get("created")) is int
            and birth.get("created") == obj["created"]
            and isinstance(obj.get("creator"), str)
            and facts.digest(row.workspace, obj["creator"]) == birth.get("creator_hash")
        ):
            at = datetime.fromtimestamp(obj["created"], tz=UTC)
            if at <= now:
                row.public_from = at
                row.binding = {**_binding(obj, row.workspace), "birth_verified": True}
    else:
        row.state = {**row.state, "member": obj.get("is_member") is True}
    _refresh_binding(row, obj, now)
    row.observed_at = now
    row.save()


def _binding(obj, team):
    creator = obj.get("creator")
    return {
        "created": obj.get("created"),
        "creator_hash": facts.digest(team, creator) if isinstance(creator, str) else "",
    }


def _refresh_binding(row, obj, now):
    binding = _binding(obj, row.workspace)
    # Once positively corroborated, a birth remains replayable if the human
    # links their two accounts later. Directory metadata alone cannot set it.
    if row.binding.get("birth_verified") and all(
        row.binding.get(k) == v for k, v in binding.items()
    ):
        binding["birth_verified"] = True
        if obj.get("is_member") is True:
            created = datetime.fromtimestamp(binding["created"], tz=UTC)
            facts.record(
                row,
                "channel_create",
                obj["creator"],
                facts.source_ts(created),
                row.room_id,
                observed=now,
            )
    row.binding = binding


def _close_or_create(payload, event, channel, observed):
    row = _room(channel)
    kind = event.get("type")
    details = event.get("channel") if isinstance(event.get("channel"), dict) else {}
    external = any(
        obj.get(key) for obj in (payload, event, details) for key in facts.SHARING
    )
    private = event.get("channel_type") in ("group", "im", "mpim") or any(
        details.get(k) for k in ("is_private", "is_group", "is_im", "is_mpim")
    )
    reduction = (
        external
        or private
        or kind
        in (
            "channel_archive",
            "channel_deleted",
            "channel_shared",
            "channel_id_changed",
            "channel_convert_to_private",
        )
        or event.get("subtype")
        in ("channel_archive", "channel_convert_to_private", "group_convert_to_channel")
    )
    if reduction:
        facts.withdraw(row, observed, "workspace_lifecycle")
        return True
    if kind == "channel_created":
        created = details.get("created")
        creator = details.get("creator")
        if (
            type(created) is not int
            or not isinstance(creator, str)
            or not facts.USER.fullmatch(creator)
        ):
            return True
        tracker = facts.scopes().filter(room_id="").first()
        if (
            not tracker
            or created < int(tracker.created_at.timestamp())
            or created > int(observed.timestamp())
        ):
            return True
        if not row.public_from and not row.withdrawn_at:
            row.state = {"birth": _binding(details, row.workspace)}
            row.save(update_fields=("state", "updated_at"))
        elif (
            row.public_from
            and not row.withdrawn_at
            and row.binding.get("created") == created
            and row.binding.get("creator_hash") == facts.digest(row.workspace, creator)
        ):
            # The authenticated creation callback arrived just after discovery.
            at = datetime.fromtimestamp(created, tz=UTC)
            if row.public_from >= at and row.public_from - at < timedelta(minutes=10):
                row.public_from = at
                row.binding = {**row.binding, "birth_verified": True}
                row.save(update_fields=("public_from", "binding", "updated_at"))
                if row.state.get("member"):
                    facts.record(
                        row,
                        "channel_create",
                        creator,
                        facts.source_ts(at),
                        channel,
                        observed=observed,
                    )
        return True
    return False


def intake(payload, *, observed):
    """Call only inside the verified service-app callback authority context."""
    from integrations.services.community_bridge.community_source import (
        authenticated_role,
    )

    if (
        not facts.enabled()
        or authenticated_role(payload) != "bot"
        or payload.get("team_id") != facts.workspace()
    ):
        return
    event = payload.get("event")
    if not isinstance(event, dict):
        return
    kind = event.get("type")
    raw = event.get("channel")
    room_id = raw.get("id") if isinstance(raw, dict) else raw
    if kind == "channel_id_changed":
        room_id = event.get("old_channel_id", room_id)
    if not isinstance(room_id, str) or not facts.CHANNEL.fullmatch(room_id):
        return
    with transaction.atomic():
        if kind in (
            "channel_created",
            "channel_archive",
            "channel_deleted",
            "channel_shared",
            "channel_id_changed",
            "channel_convert_to_private",
        ) or (
            kind == "message"
            and event.get("subtype")
            in (
                "channel_archive",
                "channel_convert_to_private",
                "group_convert_to_channel",
            )
        ):
            _close_or_create(payload, event, room_id, observed)
            return
        row = facts.active_rooms().select_for_update().filter(room_id=room_id).first()
        if not row:
            return
        if any(
            obj.get(k) for obj in (payload, event) for k in facts.SHARING
        ) or event.get("channel_type") in ("group", "mpim", "im"):
            facts.withdraw(row, observed, "private_or_shared")
            return
        if kind == "member_joined_channel" and event.get("channel_type") == "C":
            facts.record(
                row,
                "channel_join",
                event.get("user"),
                event.get("event_ts"),
                room_id,
                observed=observed,
            )
        elif kind == "message" and event.get("channel_type") == "channel":
            if event.get("subtype") == "message_deleted":
                facts.delete_message(row, event.get("deleted_ts"), observed)
            elif event.get("subtype") != "message_changed":
                facts.message(row, event, observed)


def _cursor(response):
    cursor = (response.get("response_metadata") or {}).get("next_cursor") or ""
    if (
        not isinstance(cursor, str)
        or len(cursor) > 4096
        or (response.get("has_more") and not cursor)
    ):
        raise ValueError("incomplete_slack_page")
    return cursor


def _valid_response(response, key):
    if response.get("ok") is not True or not isinstance(response.get(key), list):
        raise ValueError("invalid_slack_page")
    return response[key]


def _directory(client, snapshot, now):
    state = snapshot.state
    started = parse_datetime(state["sweep"]) if state.get("sweep") else now
    response = client.conversations_list(
        types="public_channel",
        exclude_archived=False,
        limit=200,
        cursor=state.get("cursor") or None,
    )
    rooms = _valid_response(response, "channels")
    cursor = _cursor(response)
    with transaction.atomic():
        row = _locked(snapshot)
        if not row:
            return
        for obj in rooms:
            if not isinstance(obj, dict):
                raise TypeError("invalid_slack_room")
            _observe(obj, now, started)
        if cursor:
            row.state = {"cursor": cursor, "sweep": started.isoformat()}
            row.next_scan_at = now
        else:
            for gone in (
                facts.scopes()
                .exclude(room_id="")
                .filter(
                    withdrawn_at__isnull=True,
                    public_from__isnull=False,
                    seen_at__lt=started,
                )
                .select_for_update()
                .order_by("pk")
            ):
                facts.withdraw(gone, now, "not_in_directory")
            row.state = {}
            row.covered_through = started
            next_midnight = start_of_local_day(now) + timedelta(days=1)
            row.next_scan_at = min(now + DIRECTORY_INTERVAL, next_midnight)
        row.observed_at = now
        row.save()


def _locked(snapshot):
    row = facts.scopes().select_for_update().get(pk=snapshot.pk)
    return (
        row
        if row.state.get("lease") == snapshot.state.get("lease")
        and row.scope_token == snapshot.scope_token
        else None
    )


def _claim(now, directory):
    with transaction.atomic():
        base = facts.scopes()
        if directory:
            row = _room("")
            if row.next_scan_at and row.next_scan_at > now:
                return None
        else:
            row = (
                base.exclude(room_id="")
                .filter(public_from__isnull=False, withdrawn_at__isnull=True)
                .filter(Q(next_scan_at__lte=now) | Q(next_scan_at__isnull=True))
                .select_for_update()
                .order_by("next_scan_at", "room_id")
                .first()
            )
            if not row:
                return None
        row.next_scan_at = now + LEASE
        row.state = {**row.state, "lease": uuid4().hex}
        row.save(update_fields=("state", "next_scan_at", "updated_at"))
        return row


def _finish_scan(row, state, ceiling, now):
    # A completed, cursor-exhausted history AND reply sweep can disprove older
    # facts. Exclude live callbacks received after the sweep began.
    oldest = parse_datetime(state["oldest"]) if state.get("oldest") else row.public_from
    missing = (
        facts._raw(row)
        .filter(
            kind__in=("post", "reply"),
            occurred_at__lte=ceiling,
            occurred_at__gte=oldest,
            created_at__lte=ceiling,
        )
        .exclude(metadata={"scan": state["seen"]})
        # A bounded history sweep cannot discover a reply on an older thread.
        # Its authenticated callback remains valid until an explicit deletion,
        # identity erasure or withdrawal disproves it.
        .annotate(parent_ts=Cast(KT("source__subject_id"), CharField()))
        .exclude(kind="reply", parent_ts__lt=facts.source_ts(oldest))
    )
    batch = list(
        missing.annotate(event_ts=Cast(KT("source__event_ts"), CharField()))
        .order_by("pk")
        .values_list("event_ts", flat=True)[:100]
    )
    for ts in batch:
        facts.delete_message(row, ts, now)
    if len(batch) == 100:
        row.state = {**state, "cleanup": True}
        row.next_scan_at = now
    else:
        row.covered_through = ceiling
        row.state = {"member": True}
        next_midnight = start_of_local_day(now) + timedelta(days=1)
        row.next_scan_at = min(now + HISTORY_INTERVAL, next_midnight)
    row.save()


def _scan_room(client, snapshot, now):
    state = dict(snapshot.state)
    channel = snapshot.room_id
    if not state.get("member") or not state.get("window") or state.get("verify"):
        info = client.conversations_info(channel=channel)
        obj = info.get("channel")
        if info.get("ok") is not True or not isinstance(obj, dict):
            raise ValueError("invalid_slack_room")
        if not facts.is_internal_room(obj, snapshot.workspace, channel=channel):
            with transaction.atomic():
                if row := _locked(snapshot):
                    facts.withdraw(row, now, "closed")
            return
        if obj.get("is_member") is not True:
            if not getattr(settings, "COMMUNITY_CHAT_BADGE_SLACK_AUTO_JOIN", False):
                raise ValueError("not_in_channel")
            # Revalidate immediately before joining, then check the returned room and membership.
            joined = client.conversations_join(channel=channel)
            obj = joined.get("channel")
            if (
                joined.get("ok") is not True
                or not facts.is_internal_room(obj, snapshot.workspace, channel=channel)
                or obj.get("is_member") is not True
            ):
                raise ValueError("join_unverified")
        state["member"] = True
        if "window" not in state:
            oldest = snapshot.public_from
            if snapshot.covered_through:
                oldest = max(oldest, snapshot.covered_through - HISTORY_OVERLAP)
            state.update(window=now.isoformat(), oldest=oldest.isoformat())
        state.setdefault("seen", uuid4().hex)
        with transaction.atomic():
            if row := _locked(snapshot):
                row.observed_at = now
                _refresh_binding(row, obj, now)
                if state.pop("verify", False):
                    _finish_scan(row, state, parse_datetime(state["window"]), now)
                else:
                    row.state = state
                    row.next_scan_at = now
                    row.save()
        return
    ceiling = parse_datetime(state["window"])
    if state.get("cleanup"):
        with transaction.atomic():
            if row := _locked(snapshot):
                _finish_scan(row, state, ceiling, now)
        return
    threads = list(state.get("threads", []))
    parent = threads[0] if threads else None
    kwargs = {
        "channel": channel,
        "limit": PAGE_SIZE,
        "latest": facts.source_ts(ceiling),
        "inclusive": True,
    }
    if parent:
        response = client.conversations_replies(
            **kwargs, ts=parent, cursor=state.get("replies_cursor") or None
        )
    else:
        response = client.conversations_history(
            **kwargs,
            oldest=facts.source_ts(parse_datetime(state["oldest"]) if state.get("oldest") else snapshot.public_from),
            cursor=state.get("cursor") or None,
        )
    events = _valid_response(response, "messages")
    cursor = _cursor(response)
    # A conversion, archive or shared invitation may arrive during a long
    # sweep. Verify this specific page before turning its metadata into facts.
    info = client.conversations_info(channel=channel)
    obj = info.get("channel")
    if info.get("ok") is not True or not isinstance(obj, dict):
        raise ValueError("invalid_slack_room")
    if not facts.is_internal_room(obj, snapshot.workspace, channel=channel):
        with transaction.atomic():
            if row := _locked(snapshot):
                facts.withdraw(row, now, "closed")
        return
    if obj.get("is_member") is not True:
        raise ValueError("not_in_channel")
    with transaction.atomic():
        row = _locked(snapshot)
        if not row or row.withdrawn_at:
            return
        for ev in events:
            if not isinstance(ev, dict):
                raise TypeError("invalid_slack_message")
            ts = ev.get("ts")
            at = facts.stamp(ts)
            if (
                not at
                or not row.public_from <= at <= ceiling
                or (parent and ev.get("thread_ts", ts) != parent)
            ):
                continue
            facts.message(row, ev, now, scan=state["seen"])
            if (
                not parent
                and ev.get("thread_ts", ts) == ts
                and type(ev.get("reply_count")) is int
                and ev["reply_count"] > 0
                and ts not in threads
            ):
                threads.append(ts)
        if parent:
            state["replies_cursor"] = cursor
            if not cursor:
                threads.pop(0)
        else:
            state["cursor"] = cursor
            state["history_done"] = not cursor
        state["threads"] = threads
        if not threads and state.get("history_done"):
            state["verify"] = True
        row.next_scan_at = now
        row.state = state
        row.save()


def _failure(snapshot, code, delay, now):
    with transaction.atomic():
        row = _locked(snapshot)
        if not row:
            return
        state = dict(row.state)
        if code in ("invalid_cursor", "cursor_expired"):
            state = {k: v for k, v in state.items() if k in ("member", "lease")}
        if code in ("channel_not_found", "is_archived"):
            facts.withdraw(row, now, code)
            return
        if code == "thread_not_found" and state.get("threads"):
            # The thread disappeared between history and replies. A provider tombstone
            # is authoritative and must not permanently stall unrelated room evidence.
            parent = state["threads"].pop(0)
            facts.delete_message(row, parent, now)
            state.pop("replies_cursor", None)
            if not state["threads"] and state.get("history_done"):
                state["verify"] = True
            row.state = state
            row.next_scan_at = now
            row.save()
            return
        if code == "not_in_channel":
            state["member"] = False
        state["error"] = code
        row.state = state
        row.next_scan_at = now + timedelta(seconds=max(1, delay))
        row.save()


def tick(*, client=None, now=None, limit=4):
    """Run a bounded background pass; all advance/retry state is persisted."""
    if not facts.enabled():
        return {"status": "disabled"}
    now = now or timezone.now()
    client = client or SlackBridgeClient.get_client()
    try:
        if not _bot(client):
            return {"status": "workspace_auth_unverified"}
    except (BudgetDeferred, SlackApiError, SlackRequestError, OSError):
        return {"status": "workspace_auth_waiting"}
    progress, deferred = 0, 0
    for directory in (True, *(False for _ in range(max(0, min(limit, 12))))):
        snapshot = _claim(now, directory)
        if not snapshot:
            continue
        try:
            (_directory if directory else _scan_room)(client, snapshot, now)
            progress += 1
        except BudgetDeferred as exc:
            deferred += 1
            _failure(snapshot, "rate_limited", getattr(exc, "retry_after", 60), now)
        except (SlackRequestError, OSError):
            deferred += 1
            _failure(snapshot, "provider_unavailable", 60, now)
        except SlackApiError as exc:
            deferred += 1
            known = (
                "not_in_channel",
                "channel_not_found",
                "missing_scope",
                "not_allowed_token_type",
                "is_archived",
                "invalid_cursor",
                "cursor_expired",
                "thread_not_found",
                "ratelimited",
                "invalid_auth",
                "account_inactive",
            )
            code = exc.response.get("error")
            _failure(snapshot, code if code in known else "provider_error", 300, now)
        except (TypeError, ValueError) as exc:
            deferred += 1
            known = (
                "invalid_slack_page",
                "incomplete_slack_page",
                "invalid_slack_room",
                "invalid_slack_message",
                "join_unverified",
                "not_in_channel",
            )
            _failure(
                snapshot,
                str(exc) if str(exc) in known else "invalid_provider_data",
                300,
                now,
            )
    return {
        "status": "waiting" if deferred else "ok",
        "pages": progress,
        "deferred": deferred,
    }
