"""Report privacy-preserving, provider-level public room coverage and outstanding work."""

import json
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import (
    backfill,
    relay_directory,
    relay_facts,
    relay_scopes,
    slack_facts,
)
from community_chat.volunteer.badges.public_room_scope import BadgePublicRoomScope
from community_chat.volunteer.badges.state import start_of_local_day
from community_chat.volunteer.models import BadgeRuleState


def _iso(value):
    return value.isoformat() if value else None


def _report(*, rooms, closed, directory, through, now, enabled):
    cutoff = start_of_local_day(now)
    counts = {"readable": 0, "pending": 0, "stale": 0}
    epochs, watermarks = [], []
    without_access, thread_gaps = 0, 0
    for epoch, watermark, access, authority, gap in rooms:
        epochs.append(epoch)
        if watermark:
            watermarks.append(watermark)
        if not authority:
            status = "stale"
        elif not access or not watermark:
            status = "pending"
        elif watermark < cutoff:
            status = "stale"
        else:
            status = "readable"
        counts[status] += 1
        without_access += not access
        thread_gaps += gap
    return {
        "enabled": enabled,
        "directory_status": directory,
        "directory_observed_through": _iso(through),
        "known_open": len(epochs),
        "withdrawn": closed,
        **counts,
        "awaiting_read_access": without_access,
        "thread_history_gaps": thread_gaps,
        "scope_earliest": _iso(min(epochs, default=None)),
        "scope_latest": _iso(max(epochs, default=None)),
        "oldest_scan_through": _iso(min(watermarks, default=None)),
        "latest_scan_through": _iso(max(watermarks, default=None)),
    }


def _native(now):
    stored = relay_facts.public_scopes()
    active = relay_facts.active_public_scopes()
    privacy = BadgeRuleState.objects.filter(
        community=community_id(), rule_id__startswith="relay.privacy.", cursor_at__isnull=False
    )
    closed = sum(
        1
        for key, at in privacy.values_list("rule_id", "cursor_at")
        if key.removeprefix("relay.privacy.") not in stored
        or stored[key.removeprefix("relay.privacy.")][1] <= at
    )
    health = {
        key.removeprefix("relay.health."): (epoch, kind, through)
        for key, epoch, kind, through in BadgeRuleState.objects.filter(
            community=community_id(), rule_id__startswith="relay.health."
        ).values_list("rule_id", "initialised_at", "cursor_pk", "cursor_at")
    }
    rows = []
    pending_configuration = 0
    for room, (binding, epoch) in active.items():
        known_epoch, kind, through = health.get(room, (None, None, None))
        covered = (
            known_epoch == epoch
            and kind in relay_facts.CHANNEL_TYPES
            and binding.get("channel_type", kind) == kind
        )
        if not binding.get("attestation_id") and not covered:
            pending_configuration += 1
            continue
        rows.append((epoch, through if covered else None, True, True, False))
    policy = relay_scopes.policy()
    tracker = None
    if policy:
        tracker = BadgePublicRoomScope.objects.filter(
            community=community_id(), provider="native", workspace=policy[0], room_id=""
        ).first()
    status = relay_directory.directory_status(start_of_local_day(now))
    report = _report(
        rooms=rows,
        closed=closed,
        directory=status,
        through=tracker.covered_through if tracker else None,
        now=now,
        enabled=bool(policy or stored),
    )
    report["unconfirmed_explicit_scopes"] = pending_configuration
    report["signed_directory_count"] = tracker.state.get("count") if tracker else None
    return report


def _slack(now):
    exists = bool(slack_facts.workspace())
    scopes = slack_facts.scopes()
    directory = scopes.filter(room_id="").first() if exists else None
    through = directory.covered_through if directory else None
    cutoff = start_of_local_day(now)
    fresh = now - timedelta(hours=26)
    status = "disabled"
    if slack_facts.enabled():
        status = "unobserved" if not through else "stale" if through < max(cutoff, fresh) else "ready"
    rooms = []
    closed = 0
    for row in (
        scopes.exclude(room_id="").only(
            "withdrawn_at", "public_from", "observed_at", "covered_through", "state"
        )
        if exists
        else ()
    ):
        if row.withdrawn_at:
            closed += 1
        elif row.public_from:
            rooms.append(
                (
                    row.public_from,
                    row.covered_through,
                    row.state.get("member") is True,
                    bool(row.observed_at and row.observed_at >= fresh),
                    row.state.get("thread_gap") is True,
                )
            )
    return _report(
        rooms=rooms, closed=closed, directory=status, through=through, now=now, enabled=slack_facts.enabled()
    )


class Command(BaseCommand):
    help = "Show aggregated native and Slack public-room discovery, readability, outstanding scans and coverage times."

    def add_arguments(self, parser):
        parser.add_argument("--provider", choices=("all", "native", "slack"), default="all")

    def handle(self, *args, **options):
        now = timezone.now()
        with backfill.read_only():
            providers = {
                source: fn(now)
                for source, fn in (("native", _native), ("slack", _slack))
                if options["provider"] in ("all", source)
            }
        self.stdout.write(
            json.dumps(
                {
                    "measured_at": now.isoformat(),
                    "through_local_midnight": start_of_local_day(now).isoformat(),
                    "providers": providers,
                },
                sort_keys=True,
            )
        )
