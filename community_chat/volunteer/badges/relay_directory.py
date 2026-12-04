"""Bind the native room inventory to a complete, relay-signed tenant census."""

import hashlib
import re
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..access import VolunteerError, community_id, occurrence
from ..models import BadgeRuleState
from .public_room_scope import BadgePublicRoomScope
from .relay_scopes import HEX, NATIVE, policy, verify_envelope


def _tracker(tenant):
    return BadgePublicRoomScope.objects.filter(
        community=community_id(), provider=NATIVE, workspace=tenant, room_id=""
    )


def expected_snapshot():
    """Canonical digest of every locally active native room, including explicit operator enrollments."""
    from .relay_facts import CHANNEL_TYPES, active_public_scopes

    scopes = active_public_scopes()
    manual = {
        f"relay.health.{room}" for room, (binding, _) in scopes.items() if not binding.get("attestation_id")
    }
    manual_health = {
        key: (epoch, kind)
        for key, epoch, kind in BadgeRuleState.objects.filter(
            community=community_id(), rule_id__in=manual
        ).values_list("rule_id", "initialised_at", "cursor_pk")
    }
    lines = []
    for room, (binding, epoch) in sorted(scopes.items()):
        kind = binding.get("channel_type")
        proof_id = binding.get("attestation_id", "manual")
        if proof_id == "manual":
            report = manual_health.get(f"relay.health.{room}")
            if (
                not report
                or report[0] != epoch
                or report[1] not in CHANNEL_TYPES
                or (kind and kind != report[1])
            ):
                return None
            kind = report[1]
        start = epoch.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        lines.append(f"{room}\t{start}\t{kind}\t{proof_id}\n")
    return len(lines), hashlib.sha256("".join(lines).encode()).hexdigest()


def directory_status(until):
    active = policy()
    if not active:
        return "explicit" if settings.COMMUNITY_CHAT_BADGE_RELAY_CHANNELS else "disabled"
    tenant, start = active
    tracker = _tracker(tenant).first()
    if not tracker or not tracker.covered_through:
        return "unobserved"
    if (
        tracker.covered_through < max(until, start, timezone.now() - timedelta(hours=26))
        or tracker.binding.get("relay_pubkey") != settings.COMMUNITY_CHAT_BADGE_RELAY_PUBKEY
    ):
        return "stale"
    if (tracker.state.get("count"), tracker.state.get("set_digest")) != expected_snapshot():
        return "incomplete"
    return "ready"


@transaction.atomic
def accept_directory(payload):
    active = policy()
    if not active:
        raise VolunteerError("scope_discovery_disabled", 403)
    tenant, start = active
    ev = verify_envelope(payload, kind=29879)
    tags = ev["tags"]
    if (
        [row[0] for row in tags] != ["t", "community", "tenant", "through", "count", "set_digest"]
        or [row[1] for row in tags[:3]] != ["mlai-badge-native-directory-v1", community_id(), tenant]
        or not re.fullmatch(r"(0|[1-9][0-9]{0,9})", tags[4][1])
        or not HEX.fullmatch(tags[5][1])
        or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", tags[3][1])
    ):
        raise VolunteerError("invalid_directory_attestation")
    through = occurrence(tags[3][1])
    try:
        signed = datetime.fromtimestamp(ev["created_at"], tz=UTC)
    except (ValueError, OSError, OverflowError):
        raise VolunteerError("invalid_directory_attestation") from None
    if through < start or signed > timezone.now() or through >= signed + timedelta(seconds=1):
        raise VolunteerError("invalid_directory_attestation")
    tracker, _ = (
        _tracker(tenant)
        .select_for_update()
        .get_or_create(community=community_id(), provider=NATIVE, workspace=tenant, room_id="")
    )
    if tracker.covered_through and through < tracker.covered_through:
        return "superseded"
    count, digest = int(tags[4][1]), tags[5][1]
    if expected_snapshot() != (count, digest):
        raise VolunteerError("directory_incomplete", 409)
    if tracker.covered_through == through:
        if (tracker.state.get("count"), tracker.state.get("set_digest")) != (count, digest):
            raise VolunteerError("directory_conflict", 409)
        return "exists"
    fresh = timezone.now() - timedelta(hours=26)
    restoring = through >= fresh and directory_status(fresh) != "ready"
    tracker.observed_at, tracker.covered_through, tracker.seen_at = signed, through, timezone.now()
    tracker.binding = {"relay_pubkey": ev["pubkey"]}
    tracker.state = {"count": count, "set_digest": digest, "attestation": ev}
    tracker.save(
        update_fields=("observed_at", "covered_through", "seen_at", "binding", "state", "updated_at")
    )
    if restoring:
        from .relay_facts import active_public_scopes, retry_recently_restored_rooms

        retry_recently_restored_rooms(list(active_public_scopes()))
    return "recorded"
