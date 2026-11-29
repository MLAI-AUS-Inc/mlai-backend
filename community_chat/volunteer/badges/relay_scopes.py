"""Tenant-pinned public room scope attestations issued by the native relay."""

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from coincurve import PublicKeyXOnly
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..access import VolunteerError, community_id, occurrence
from .public_room_scope import BadgePublicRoomScope

NATIVE = "native"
KIND = 29878
HEX = re.compile(r"[0-9a-f]{64}\Z")
COORDINATE = re.compile(r"30617:[0-9a-f]{64}:[A-Za-z0-9._/-]{1,180}\Z")
FIELDS = (
    "community",
    "tenant",
    "h",
    "channel_type",
    "public_from",
    "basis",
    "creation_event",
    "update",
    "update_root",
)


def policy():
    """An explicit tenant and prospective start opt the deployment into discovery."""
    tenant = settings.COMMUNITY_CHAT_BADGE_RELAY_TENANT
    raw = settings.COMMUNITY_CHAT_BADGE_RELAY_DISCOVERY_FROM
    try:
        start = parse_datetime(raw)
        if (
            str(UUID(tenant)) == tenant
            and start
            and timezone.is_aware(start)
            and HEX.fullmatch(settings.COMMUNITY_CHAT_BADGE_RELAY_PUBKEY)
        ):
            return tenant, start
    except (TypeError, ValueError):
        pass
    return None


def _deny():
    raise VolunteerError("invalid_scope_attestation", 400)


def update_room(update):
    """Match the canonical Chat startup discussion UUID derived from the published update ID."""
    raw = hashlib.sha256(f"mlai:startup-update-discussion:v1:{update}".encode()).digest()[:16]
    return str(UUID(bytes=raw, version=5))


def verify_envelope(payload, *, kind):
    if (
        not isinstance(payload, dict)
        or set(payload) != {"community", "attestation"}
        or payload["community"] != community_id()
    ):
        _deny()
    ev = payload["attestation"]
    if not isinstance(ev, dict) or set(ev) != {
        "id",
        "sig",
        "pubkey",
        "kind",
        "created_at",
        "tags",
        "content",
    }:
        _deny()
    if (
        type(ev["kind"]) is not int
        or ev["kind"] != kind
        or ev["content"] != ""
        or ev["pubkey"] != settings.COMMUNITY_CHAT_BADGE_RELAY_PUBKEY
        or not isinstance(ev["id"], str)
        or not HEX.fullmatch(ev["id"])
        or not isinstance(ev["sig"], str)
        or not re.fullmatch(r"[0-9a-f]{128}", ev["sig"])
        or type(ev["created_at"]) is not int
    ):
        _deny()
    tags = ev["tags"]
    if (
        not isinstance(tags, list)
        or len(tags) > 1034
        or any(
            not isinstance(tag, list)
            or len(tag) != 2
            or not all(isinstance(value, str) and len(value) <= 255 for value in tag)
            for tag in tags
        )
    ):
        _deny()
    wire = json.dumps(
        [0, ev["pubkey"], ev["created_at"], kind, tags, ""], separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(wire.encode()).digest()
    try:
        valid = hmac.compare_digest(digest.hex(), ev["id"]) and PublicKeyXOnly(
            bytes.fromhex(ev["pubkey"])
        ).verify(bytes.fromhex(ev["sig"]), digest)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        _deny()
    return ev


def _verified(payload, tenant, start):
    ev = verify_envelope(payload, kind=KIND)
    tags = ev["tags"]
    if (
        len(tags) < 10
        or tags[0] != ["t", "mlai-badge-native-scope-v1"]
        or tuple(pair[0] for pair in tags[1:10]) != FIELDS
        or any(tag[0] != "repo" for tag in tags[10:])
    ):
        _deny()
    fields = dict(tags[1:10])
    repos = [r[1] for r in tags[10:]]
    if (
        fields["community"] != community_id()
        or fields["tenant"] != tenant
        or fields["channel_type"] not in {"stream", "forum", "workflow"}
        or fields["basis"] not in {"created", "observed"}
        or repos != sorted(set(repos))
        or any(not COORDINATE.fullmatch(r) for r in repos)
    ):
        _deny()
    try:
        room = str(UUID(fields["h"]))
        observed = datetime.fromtimestamp(ev["created_at"], tz=UTC)
    except (ValueError, OverflowError, OSError):
        _deny()
    epoch = occurrence(fields["public_from"])
    if (
        room != fields["h"]
        or epoch < start
        or epoch >= observed + timedelta(seconds=1)
        or observed > timezone.now()
        or observed + timedelta(seconds=1) <= start
        or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", fields["public_from"])
    ):
        _deny()
    origin = fields["creation_event"]
    if (fields["basis"] == "created" and not HEX.fullmatch(origin)) or (
        fields["basis"] == "observed" and origin
    ):
        _deny()
    update, root = fields["update"], fields["update_root"]
    if (update or root) and (
        not re.fullmatch(r"[1-9][0-9]{0,15}", update)
        or int(update) > 9007199254740991
        or not HEX.fullmatch(root)
        or room != update_room(update)
        or fields["channel_type"] != "stream"
        or (origin and root != origin)
    ):
        _deny()
    binding = {
        "public_from": epoch.isoformat(),
        "channel_type": fields["channel_type"],
        "basis": fields["basis"],
        "creation_event": origin,
        "repo_coordinates": repos,
    }
    if update:
        binding.update(update_id=int(update), update_root=root)
    return room, epoch, observed, binding


def stored_scopes(room=None):
    active = policy()
    if not active:
        return {}
    tenant, start = active
    rows = BadgePublicRoomScope.objects.filter(
        community=community_id(),
        provider=NATIVE,
        workspace=tenant,
        public_from__gte=start,
        binding__relay_pubkey=settings.COMMUNITY_CHAT_BADGE_RELAY_PUBKEY,
    )
    if room is not None:
        rows = rows.filter(room_id=room)
    return {
        room_id: (
            {
                **binding,
                "binding_observed_at": state["binding_observed_at"],
                "attestation_id": state["attestation"]["id"],
            },
            epoch,
        )
        for room_id, binding, epoch, state in rows.values_list("room_id", "binding", "public_from", "state")
    }


@transaction.atomic
def attest(payload):
    """Keep the latest authenticated projection per room, without reading outside its attested interval."""
    from .relay_facts import _lock_room, scope_token

    active = policy()
    if not active:
        raise VolunteerError("scope_discovery_disabled", 403)
    tenant, start = active
    room, epoch, observed, binding = _verified(payload, tenant, start)
    privacy = _lock_room(room)
    if privacy.cursor_at is not None and privacy.cursor_at >= epoch:
        return "superseded"
    key = {"community": community_id(), "provider": NATIVE, "workspace": tenant, "room_id": room}
    row = BadgePublicRoomScope.objects.select_for_update().filter(**key).first()
    old = row.binding if row else {}
    if old:
        if epoch < row.public_from or observed < row.observed_at:
            return "superseded"
        if epoch == row.public_from:
            if old.get("relay_pubkey") != settings.COMMUNITY_CHAT_BADGE_RELAY_PUBKEY or any(
                old[field] != binding[field] for field in ("channel_type", "basis", "creation_event")
            ):
                raise VolunteerError("scope_conflict", 409)
        elif privacy.cursor_at is None or privacy.cursor_at < row.public_from:
            raise VolunteerError("scope_requires_withdrawal", 409)
    # A re-added project or updated Pulse root starts its own public interval.
    # Earlier signed subjects for a departed binding must never vest on replay.
    binding["relay_pubkey"] = settings.COMMUNITY_CHAT_BADGE_RELAY_PUBKEY
    same_epoch = old and row.public_from == epoch
    old_repos = old.get("repo_from", {}) if same_epoch else {}
    first_seen = observed.isoformat() if same_epoch else epoch.isoformat()
    binding["repo_from"] = {repo: old_repos.get(repo, first_seen) for repo in binding["repo_coordinates"]}
    if "update_root" in binding:
        same_update = same_epoch and old.get("update_root") == binding["update_root"]
        binding["update_from"] = old["update_from"] if same_update else first_seen
    if row and old != binding and observed == row.observed_at:
        raise VolunteerError("scope_conflict", 409)
    if row and observed == row.observed_at:
        return "exists"
    previous_through = row.covered_through if row and old == binding else None
    changed = old != binding
    if changed:
        from ..models import BadgeRuleState, VolunteerSourceReceipt
        from .relay_facts import QUALIFIED

        def specialized_tokens(binding):
            if not binding:
                return set()
            prior_epoch = binding["public_from"]
            tokens = {
                scope_token(room, prior_epoch, repo=coord, binding_from=date)
                for coord, date in binding.get("repo_from", {}).items()
            }
            if binding.get("update_root"):
                tokens.add(
                    scope_token(
                        room,
                        prior_epoch,
                        update=binding["update_id"],
                        root=binding["update_root"],
                        binding_from=binding["update_from"],
                    )
                )
            return tokens

        retired = specialized_tokens(old) - specialized_tokens(binding)
        if retired:
            VolunteerSourceReceipt.objects.filter(
                community=community_id(),
                origin=QUALIFIED,
                status="recorded",
                source__channel_id=room,
                source__scope_token__in=retired,
            ).update(status="withdrawn", updated_at=timezone.now())

        BadgeRuleState.objects.filter(community=community_id(), rule_id=f"relay.health.{room}").update(
            cursor_at=None
        )
    binding_observed_at = observed if changed else parse_datetime(row.state["binding_observed_at"])
    BadgePublicRoomScope.objects.update_or_create(
        **key,
        defaults={
            "room_kind": binding["channel_type"],
            "public_from": epoch,
            "observed_at": observed,
            "seen_at": timezone.now(),
            "binding": binding,
            "covered_through": previous_through,
            "withdrawn_at": None,
            "scope_token": scope_token(room, epoch.isoformat()),
            "state": {
                "attestation": payload["attestation"],
                "binding_observed_at": binding_observed_at.isoformat(),
            },
        },
    )
    return "exists" if old == binding else "recorded"


def record_frontier(room, epoch, through):
    active = policy()
    if not active:
        return
    rows = BadgePublicRoomScope.objects.filter(
        community=community_id(),
        provider=NATIVE,
        workspace=active[0],
        room_id=room,
        public_from=epoch,
        withdrawn_at__isnull=True,
    )
    current = rows.values("covered_through").first()
    if not current or (current["covered_through"] and current["covered_through"] >= through):
        return
    rows.update(covered_through=through)
    fresh = timezone.now() - timedelta(hours=26)
    if through >= fresh and (not current["covered_through"] or current["covered_through"] < fresh):
        from .relay_facts import retry_recently_restored_rooms

        retry_recently_restored_rooms([room])


def record_withdrawal(room, when):
    active = policy()
    if active:
        BadgePublicRoomScope.objects.filter(
            community=community_id(),
            provider=NATIVE,
            workspace=active[0],
            room_id=room,
            public_from__lte=when,
        ).filter(Q(withdrawn_at__isnull=True) | Q(withdrawn_at__lt=when)).update(
            withdrawn_at=when, covered_through=None
        )
