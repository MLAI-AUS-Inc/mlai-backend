"""Authenticated, content-free public relay evidence. All IDs are scoped to a trusted deployment."""

from datetime import timedelta
from hashlib import sha256
import re
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, Min, OuterRef, Q, Subquery
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..access import VolunteerError, community_id, historical_counterparty_for_key, occurrence
from ..models import BadgeRuleState, VolunteerSourceReceipt
from .member_identity import canonical_badge_member
from . import relay_scopes

RAW = "relay_badge_fact"
QUALIFIED = "relay_badge_qualified"
KINDS = {
    "huddle_join": (48101,), "huddle_leave": (48102,), "huddle_end": (48103,),
    "channel_create": (9007,), "channel_join": (44100,), "channel_archive": (9002,),
    "channel_private": (9002,), "post": (9,), "reply": (9,), "forum_post": (45001,),
    "forum_comment": (45003,), "canvas_create": (40100,), "canvas_edit": (40100,), "pulse_comment": (9,),
    "workflow_create": (30620,), "workflow_trigger": (46020,),
    "pr_open": (1618,), "pr_merge": (1631,), "pr_reopen": (1630, 1632, 1633),
    "retract": (5, 9005),
}
RELAY_SIGNED = {"huddle_join", "huddle_leave", "huddle_end", "channel_join"}
HEX = re.compile(r"[0-9a-f]{64}\Z")
OBJECT_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
CHANNEL_TYPES = {"stream", "forum", "workflow"}
FIELDS = {"community", "event_id", "kind", "action", "channel_id", "subject_id", "occurred_at",
          "signer_pubkey", "actor_pubkey", "repo_coordinate", "update_id"}


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _hex(value):
    return isinstance(value, str) and HEX.fullmatch(value)


def public_scopes(room_id=None):
    scopes = {}
    for room, binding in settings.COMMUNITY_CHAT_BADGE_RELAY_CHANNELS.items():
        if room_id is not None and room != room_id:
            continue
        if not _uuid(room) or not isinstance(binding, dict):
            continue
        try:
            at = parse_datetime(binding["public_from"])
        except (KeyError, TypeError, ValueError):
            continue
        if at and timezone.is_aware(at):
            scopes[room] = (binding, at)
    scopes.update(relay_scopes.stored_scopes(room_id))
    return scopes


def active_public_scopes():
    scopes = public_scopes()
    if not scopes:
        return {}
    closed = dict(BadgeRuleState.objects.filter(community=community_id(),
        rule_id__in=[f"relay.privacy.{room}" for room in scopes], cursor_at__isnull=False)
        .values_list("rule_id", "cursor_at"))
    return {room: (binding, epoch) for room, (binding, epoch) in scopes.items()
            if (ended := closed.get(f"relay.privacy.{room}")) is None or ended < epoch}


def scope_token(room, epoch, *, repo="", update=None, root="", binding_from=""):
    """Compact stable identity of this exact public epoch and product binding."""
    parts = (room, epoch, repo, str(update or ""), root)
    if binding_from:
        parts += (binding_from,)
    return sha256("\n".join(parts).encode()).hexdigest()


def fresh_public_scopes():
    """Keep explicitly enrolled scopes and require recent independent evidence for dynamic rooms."""
    from .relay_directory import directory_status
    scopes = active_public_scopes()
    policy = relay_scopes.policy()
    if not policy:
        return scopes
    fresh = timezone.now() - timedelta(hours=26)
    manual = {room: scope for room, scope in scopes.items() if not scope[0].get("attestation_id")}
    if directory_status(fresh) != "ready":
        return manual
    healthy = set(relay_scopes.BadgePublicRoomScope.objects.filter(
        community=community_id(), provider=relay_scopes.NATIVE, workspace=policy[0],
        withdrawn_at__isnull=True, covered_through__gte=fresh,
    ).exclude(room_id="").values_list("room_id", flat=True))
    return {room: scope for room, scope in scopes.items() if room in manual or room in healthy}


def permitted_scope_tokens(badge, *, fresh=False):
    scopes = fresh_public_scopes() if fresh else active_public_scopes()
    updates = set()
    if badge == "chat.pulse":
        from startup_updates.models import MonthlyUpdateDraft
        ids = {b.get("update_id") for b, epoch in scopes.values() if type(b.get("update_id")) is int}
        updates = set(MonthlyUpdateDraft.objects.filter(pk__in=ids, published_at__isnull=False,
                      audience_visibility=["public"]).values_list("pk", flat=True))
    tokens = []
    for room, (binding, epoch) in scopes.items():
        at = epoch.isoformat()
        if badge == "chat.repo":
            tokens.extend(scope_token(room, at, repo=repo, binding_from=binding.get("repo_from", {}).get(repo, ""))
                          for repo in binding.get("repo_coordinates", []))
        elif badge == "chat.pulse":
            if binding.get("update_id") in updates and _hex(binding.get("update_root")):
                tokens.append(scope_token(room, at, update=binding["update_id"], root=binding["update_root"],
                                          binding_from=binding.get("update_from","")))
        else:
            tokens.append(scope_token(room, at))
    return tokens


def _unavailable():
    raise VolunteerError("source_unavailable", 403)


def _scope(body):
    room = body.get("channel_id")
    if body.get("community") != community_id() or not _uuid(room):
        _unavailable()
    binding = public_scopes(room).get(room)
    if not binding:
        _unavailable()
    return room, *binding


def _lock_room(room, *, community=None):
    # This is the collection cursor for one privacy epoch. Persist it even
    # when the room has no attributable member events yet. It also serializes
    # independent origins/participants racing to qualify the same subject.
    state, _ = BadgeRuleState.objects.select_for_update().get_or_create(
        community=community or community_id(), rule_id=f"relay.privacy.{room}",
        defaults={"rule_version": 1, "initialised_at": timezone.now()},
    )
    return state


@transaction.atomic
def record_health(payload):
    """Accept a successfully exhausted collector snapshot, including an empty one."""
    if (not isinstance(payload, dict) or
            set(payload) != {"community", "channel_id", "public_from", "caught_up_through", "channel_type"} or
            not isinstance(payload["channel_type"], str) or payload["channel_type"] not in CHANNEL_TYPES):
        raise VolunteerError("invalid_relay_health")
    room, _, _ = _scope(payload)
    privacy = _lock_room(room)
    room, binding, epoch = _scope(payload)
    channel_type = payload["channel_type"]
    if binding.get("channel_type", channel_type) != channel_type:
        _unavailable()
    stated_epoch = occurrence(payload["public_from"])
    through = occurrence(payload["caught_up_through"])
    if binding.get("binding_observed_at") and through < parse_datetime(binding["binding_observed_at"]):
        _unavailable()
    if stated_epoch != epoch or through < epoch or (privacy.cursor_at and privacy.cursor_at >= epoch):
        _unavailable()
    health, _ = BadgeRuleState.objects.get_or_create(
        community=community_id(), rule_id=f"relay.health.{room}",
        defaults={"rule_version": 1, "initialised_at": epoch},
    )
    if health.initialised_at != epoch or health.cursor_at is None or health.cursor_at <= through:
        health.initialised_at, health.cursor_at, health.last_run_at = epoch, through, timezone.now()
        health.cursor_pk = channel_type
        health.save(update_fields=("initialised_at", "cursor_at", "cursor_pk", "last_run_at", "updated_at"))
    relay_scopes.record_frontier(room, epoch, through)
    return "recorded"


def shadow_feed_status(badge, until):
    """A completed scan of every relevant public room in this exact epoch through local midnight."""
    from .state import start_of_local_day
    from .relay_directory import directory_status
    directory = directory_status(until)
    if directory not in ("ready","explicit","disabled"):
        return "waiting"
    scopes = active_public_scopes()
    if badge == "chat.repo":
        scopes = {room: v for room, v in scopes.items() if v[0].get("repo_coordinates")}
    elif badge == "chat.pulse":
        from startup_updates.models import MonthlyUpdateDraft
        updates = {binding.get("update_id") for binding, _ in scopes.values() if type(binding.get("update_id")) is int}
        public_ids = set(MonthlyUpdateDraft.objects.filter(pk__in=updates, published_at__isnull=False,
                         audience_visibility=["public"]).values_list("pk", flat=True))
        scopes = {room: (binding, epoch) for room, (binding, epoch) in scopes.items()
                  if binding.get("update_id") in public_ids and _hex(binding.get("update_root"))}
    kinds = {"chat.forum": {"forum"}, "chat.thread": {"stream", "workflow"},
             "chat.channel": {"stream", "workflow"}, "chat.pulse": {"stream"}}.get(badge, CHANNEL_TYPES)
    wanted = {f"relay.health.{room}": (binding, epoch) for room, (binding, epoch) in scopes.items()
              if binding.get("channel_type") is None or binding["channel_type"] in kinds}
    health = {key: (epoch, kind, at) for key, epoch, kind, at in BadgeRuleState.objects.filter(
        community=community_id(), rule_id__in=wanted).values_list("rule_id", "initialised_at", "cursor_pk", "cursor_at")}
    yesterday = start_of_local_day(until - timedelta(microseconds=1))
    eligible, waiting = False, False
    for key, (binding, epoch) in wanted.items():
        reported_epoch, reported_kind, through = health.get(key, (None, None, None))
        known = reported_kind if reported_epoch == epoch and reported_kind in CHANNEL_TYPES else None
        if known and known not in kinds:
            continue
        if epoch > yesterday:
            continue
        # A configured type can rule a scope out. Only a collector's typed
        # observation can positively establish the room and its coverage.
        eligible = True
        if known is None or through is None or through < until:
            waiting = True
    if not eligible:
        return "unconfigured"
    return "waiting" if waiting else "ready"


def _withdraw(room, at, state):
    if state.cursor_at is None or at > state.cursor_at:
        state.cursor_at = at
        state.save(update_fields=("cursor_at", "updated_at"))
    relay_scopes.record_withdrawal(room, at)
    # Preserve qualified evidence for a later independently enrolled epoch.
    # Existing older epochs never become eligible again.
    rows = VolunteerSourceReceipt.objects.filter(community=community_id(), origin=QUALIFIED,
                                                source__channel_id=room, status="recorded")
    scope = public_scopes(room).get(room)
    binding = scope[1] if scope else None
    if binding and binding > at:
        rows = rows.exclude(source__epoch=binding.isoformat())
    rows.update(status="withdrawn", updated_at=timezone.now())


@transaction.atomic
def withdraw(payload):
    if not isinstance(payload, dict) or set(payload) != {"community", "channel_id", "withdrawn_at"}:
        raise VolunteerError("invalid_receipt")
    room = payload["channel_id"]
    if payload["community"] != community_id() or not _uuid(room):
        _unavailable()
    when = occurrence(payload["withdrawn_at"])
    active = relay_scopes.policy()
    if room not in public_scopes(room) and (not active or when < active[1]):
        _unavailable()
    _withdraw(room, when, _lock_room(room))


def public_update(update_id):
    from startup_updates.models import MonthlyUpdateDraft
    return MonthlyUpdateDraft.objects.filter(pk=update_id, published_at__isnull=False,
                                              audience_visibility=["public"])


def _outside_startup(update_id, member_id, when):
    from core.models import SlackFounderAccountLink
    from founder_tools.models import StartupMembership, StartupMembershipEvent, VibeRaisingCompany
    draft = public_update(update_id).filter(published_at__lte=when).values("organization_id").first()
    if not draft:
        return False
    peers = SlackFounderAccountLink.objects.filter(verified_at__lte=timezone.now()).filter(
        Q(slack_user_id=member_id) | Q(founder_user_id=member_id)
    ).values_list("slack_user_id", "founder_user_id")
    accounts = {member_id} | {uid for pair in peers for uid in pair}
    companies = VibeRaisingCompany.objects.filter(organization_id=draft["organization_id"])
    if not companies.exists() or companies.filter(profile__user_id__in=accounts).exists():
        return False
    # Handle removal and readmission: the current membership row alone can
    # only describe its latest spell. Legacy rows without events keep dates.
    membership_events = StartupMembershipEvent.objects.filter(
        company_id=OuterRef("company_id"), subject_id=OuterRef("user_id"), created_at__lte=when,
        kind__in=("joined", "rejoined", "removed", "account_merged"),
    ).order_by("-created_at", "-pk")
    memberships = StartupMembership.objects.filter(company__in=companies, user_id__in=accounts).annotate(
        historical=Subquery(membership_events.values("kind")[:1]))
    return not memberships.filter(Q(historical__in=("joined", "rejoined", "account_merged")) |
        (Q(historical__isnull=True, joined_at__lte=when) &
         (Q(removed_at__isnull=True) | Q(removed_at__gt=when)))).exists()


def _check(body, room, binding):
    action, kind = body.get("action"), body.get("kind")
    event, subject, signer = body.get("event_id"), body.get("subject_id"), body.get("signer_pubkey")
    actor = body.get("actor_pubkey", signer)
    if (not isinstance(action, str) or type(kind) is not int or kind not in KINDS.get(action, ()) or
            not _hex(event) or not _hex(signer) or not _hex(actor) or not isinstance(subject, str)):
        raise VolunteerError("invalid_relay_fact")
    if action in RELAY_SIGNED:
        if signer != settings.COMMUNITY_CHAT_BADGE_RELAY_PUBKEY or not body.get("actor_pubkey"):
            _unavailable()
    elif actor != signer:
        _unavailable()
    if action.startswith("channel_"):
        okay = subject == room
    elif action.startswith("huddle_"):
        okay = _uuid(subject)
    elif action in ("canvas_edit", "canvas_create"):
        okay = subject == room
    elif action in ("workflow_create", "workflow_trigger"):
        okay = OBJECT_ID.fullmatch(subject)
    else:
        okay = _hex(subject)
    if not okay or (action in ("post", "forum_post", "pr_open") and subject != event):
        raise VolunteerError("invalid_relay_subject")
    repo = body.get("repo_coordinate")
    if action.startswith("pr_") or (repo is not None and action == "retract"):
        if (not isinstance(repo, str) or repo not in binding.get("repo_coordinates", []) or
                not re.fullmatch(r"30617:[0-9a-f]{64}:[A-Za-z0-9._/-]{1,180}", repo)):
            _unavailable()
        if action == "pr_merge" and signer != repo.split(":", 2)[1]:
            _unavailable()
    elif repo is not None:
        raise VolunteerError("invalid_relay_fact")
    update = body.get("update_id")
    if action == "pulse_comment":
        if type(update) is not int or update != binding.get("update_id") or subject != binding.get("update_root"):
            _unavailable()
    elif update is not None:
        raise VolunteerError("invalid_relay_fact")
    return action, event, subject, signer, actor


def _raw(room, epoch, *, community=None):
    return VolunteerSourceReceipt.objects.filter(
        community=community or community_id(), origin=f"{RAW}:{room}", status="recorded", source__channel_id=room,
        source__epoch=epoch.isoformat(),
    )


def _control_id(room, epoch, action, subject, signer=""):
    parts = (room, epoch.isoformat(), action, subject, signer)
    return "relay.control." + sha256("\n".join(parts).encode()).hexdigest()[:48]


def _system_control(raw, source, meta, at, *, community=None):
    """Keep accepted removal/archival signals from unlinked moderators and retired authors.

    These terminal events need no beneficiary. The scoped collection watermark
    stores enough to invalidate a target even when it arrives after the removal.
    """
    from types import SimpleNamespace
    community = community or community_id()
    room, subject = source["channel_id"], source["subject_id"]
    epoch = parse_datetime(source["epoch"])
    action = "channel_archive" if meta["kind"] == 9002 else "retract"
    signer = meta["signer"] if meta["kind"] == 5 else ""
    key = _control_id(room, epoch, action, subject, signer)
    control, created = BadgeRuleState.objects.get_or_create(community=community, rule_id=key,
        defaults={"initialised_at": timezone.now(), "rule_version": 1, "cursor_at": at})
    if not created:
        at = min(control.cursor_at, at) if action == "channel_archive" else max(control.cursor_at, at)
        if control.cursor_at != at:
            control.cursor_at = at
            control.save(update_fields=("cursor_at", "updated_at"))
    if action == "channel_archive":
        _refresh(raw, SimpleNamespace(kind=action, source=source, community=community))
    else:
        _retract(raw, subject, at, signer)
    return "recorded"


def _retract(raw, subject, at, author):
    targets = raw.filter(source__event_id=subject, occurred_at__lte=at).exclude(kind="retract")
    if author:
        targets = targets.filter(metadata__signer=author)
    for target in targets.order_by("pk"):
        target.status = "retracted"
        target.save(update_fields=("status", "updated_at"))
        _refresh(raw, target)


def _has_retraction(raw, room, epoch, event, signer, at):
    keys = [_control_id(room, epoch, "retract", event, author) for author in ("", signer)]
    if BadgeRuleState.objects.filter(community=community_id(), rule_id__in=keys, cursor_at__gte=at).exists():
        return True
    return raw.filter(kind="retract", source__subject_id=event, occurred_at__gte=at).filter(
        Q(metadata__kind=9005) | Q(metadata__signer=signer)
    ).exists()


def _locked_device_owner(actor_key, when):
    """Serialize account linking before room locks, preserving source-time device ownership."""
    from agent_runtime.models import AgentInstallation
    from django.contrib.auth import get_user_model
    from core.models import SlackFounderAccountLink

    if not _hex(actor_key) or AgentInstallation.objects.filter(public_key=actor_key).exists():
        return None
    owner = historical_counterparty_for_key(actor_key, when)
    # The link service locks both principals in ascending PK order. A link
    # racing the first capture either rebinds our committed row or completes
    # before we read the canonical member under the device owner's lock.
    related = SlackFounderAccountLink.objects.filter(slack_user_id=owner.pk).values("founder_user_id")
    locked = list(get_user_model().objects.filter(Q(pk=owner.pk) | Q(pk__in=related))
                  .select_for_update(no_key=True).order_by("pk").values_list("pk", flat=True))
    return owner.pk if owner.pk in locked else None


@transaction.atomic
def ingest(body):
    if not isinstance(body, dict) or set(body) - FIELDS:
        raise VolunteerError("invalid_relay_fact")
    room = body.get("channel_id")
    if body.get("community") != community_id() or not _uuid(room):
        _unavailable()
    # Serialize attestation updates, withdrawals and ingestion before reading scope.
    # An unauthorised room must not allocate a control row.
    _scope(body)
    at = occurrence(body.get("occurred_at"))
    owner = None
    owner_error = None
    if body.get("action") != "channel_private":
        try:
            owner = _locked_device_owner(body.get("actor_pubkey", body.get("signer_pubkey")), at)
        except VolunteerError as exc:
            owner_error = exc
    state = _lock_room(room)
    room, binding, epoch = _scope(body)
    action, event, subject, signer, actor_key = _check(body, room, binding)
    if at < epoch:
        _unavailable()
    if action == "channel_create" and "basis" in binding:
        if binding["basis"] != "created" or event != binding["creation_event"] or at != epoch:
            _unavailable()
    if action == "channel_private":
        _withdraw(room, at, state)
        return "recorded"
    if state.cursor_at and state.cursor_at >= epoch:
        _unavailable()
    source = {"channel_id": room, "epoch": epoch.isoformat(), "event_id": event, "subject_id": subject}
    for key in ("repo_coordinate", "update_id"):
        if key in body:
            source[key] = body[key]
    binding_from = binding.get("repo_from", {}).get(source.get("repo_coordinate"), "")
    if action == "pulse_comment":
        binding_from = binding.get("update_from", "")
    if binding_from:
        if at < parse_datetime(binding_from):
            _unavailable()
        source["binding_from"] = binding_from
    meta = {"kind": body["kind"], "signer": signer, "actor_key": actor_key}
    raw = _raw(room, epoch)
    key = f"relay-fact:{event}:{action}" + (f":{subject}" if action == "retract" else "")
    matching = VolunteerSourceReceipt.objects.filter(community=community_id(), source_key=key)
    staff_ok = action in ("retract", "channel_archive", "huddle_end", "huddle_leave")
    member = canonical_badge_member([owner], staff_ok=staff_ok)
    if member is None:
        if action in ("retract", "channel_archive"):
            return _system_control(raw, source, meta, at)
        # A later exhaustive replay may positively establish that a formerly
        # valid account no longer participates. Only the exact source may
        # withdraw its old contribution; provider transport failures propagate.
        old = matching.filter(occurred_at=at, source=source, metadata=meta, status="recorded").first()
        if old:
            old.status = "ineligible"
            old.save(update_fields=("status", "updated_at"))
            _refresh(raw, old)
            return "exists"
        if owner_error:
            raise owner_error
        _unavailable()
    qualifies = action != "pulse_comment" or _outside_startup(body["update_id"], member, at)
    if not qualifies and not matching.exists():
        _unavailable()
    row, created = VolunteerSourceReceipt.objects.get_or_create(
        community=community_id(), source_key=key, defaults=dict(
            actor_id=member, origin=f"{RAW}:{room}", kind=action, occurred_at=at, status="recorded", source=source, metadata=meta))
    if not created:
        if (row.occurred_at, row.source, row.metadata) != (at, source, meta):
            raise VolunteerError("source_conflict", 409)
        owner_changed = row.actor_id != member
        next_status = row.status
        if not qualifies and row.status == "recorded":
            next_status = "ineligible"
        elif qualifies and row.status == "ineligible":
            next_status = "retracted" if _has_retraction(raw, room, epoch, event, signer, at) else "recorded"
        if owner_changed:
            if canonical_badge_member([row.actor_id, owner], staff_ok=staff_ok) != member:
                raise VolunteerError("source_conflict", 409)
            row.actor_id = member
        if owner_changed or row.status != next_status:
            row.status = next_status
            row.save(update_fields=("actor", "status", "updated_at"))
            _refresh(raw, row)
        return "exists"
    if action == "retract":
        _retract(raw, subject, at, signer if body["kind"] == 5 else "")
    else:
        # Apply an authorized earlier-delivered tombstone when its target arrives.
        if _has_retraction(raw, room, epoch, event, signer, at):
            row.status = "retracted"
            row.save(update_fields=("status", "updated_at"))
        _refresh(raw, row)
    return "recorded"


def _first(query):
    return query.order_by("occurred_at", "source_key").values("actor_id", "occurred_at", "source_key", "metadata__signer").first()


def _discussed(rows, root_kind, reply_kind, needed):
    root = _first(rows.filter(kind=root_kind))
    if not root:
        return {}
    # One earliest contribution per other canonical human. The DB returns
    # at most the threshold, even in a long-lived busy thread.
    responders = (rows.filter(kind=reply_kind, occurred_at__gte=root["occurred_at"])
                  .exclude(actor_id=root["actor_id"]).values("actor_id")
                  .annotate(at=Min("occurred_at")).order_by("at", "actor_id"))
    first = list(responders.values_list("at", flat=True)[:needed])
    return {root["actor_id"]: first[-1]} if len(first) == needed else {}


def _channel(raw, source, community):
    root = _first(raw.filter(kind="channel_create"))
    if not root:
        return {}
    start, owner = root["occurred_at"], root["actor_id"]
    end = start + timedelta(days=30)
    archive_id = _control_id(source["channel_id"], parse_datetime(source["epoch"]), "channel_archive", source["channel_id"])
    if BadgeRuleState.objects.filter(community=community, rule_id=archive_id, cursor_at__lte=end).exists():
        return {}
    if raw.filter(kind="channel_archive", occurred_at__gte=start, occurred_at__lte=end).exists():
        return {}
    joins = raw.filter(kind="channel_join", occurred_at__gte=start, occurred_at__lte=end).exclude(actor_id=owner)
    five = list(joins.values("actor_id").annotate(first=Min("occurred_at")).order_by("first", "actor_id")
                .values_list("first", flat=True)[:5])
    if len(five) < 5:
        return {}
    prior_join = joins.filter(actor_id=OuterRef("actor_id"), occurred_at__lte=OuterRef("occurred_at"))
    posters = (raw.filter(kind__in=("post", "reply"), occurred_at__range=(start, end)).filter(Exists(prior_join))
               .values("actor_id").annotate(first=Min("occurred_at")).order_by("first", "actor_id"))
    three = list(posters.values_list("first", flat=True)[:3])
    return {owner: max(five[-1], three[-1])} if len(three) == 3 else {}


def _huddle(rows):
    # A participant's join needs an explicit leave or a trusted room end.
    # A new join by the same device starts a fresh interval. Compare only
    # positive-duration intersections, including at most one unit per human.
    terminal = _first(rows.filter(kind="huddle_end"))
    room_end = terminal["occurred_at"] if terminal else None
    events = rows.filter(kind__in=("huddle_join", "huddle_leave", "huddle_end"))
    if room_end:
        events = events.filter(occurred_at__lte=room_end)
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models import TextField
    from django.db.models.functions import Cast
    events = events.annotate(device=Cast(KeyTextTransform("actor_key", "metadata"), TextField()))
    following = events.filter(device=OuterRef("device"), occurred_at__gt=OuterRef("occurred_at")).order_by(
        "occurred_at", "source_key")
    simultaneous_exit = events.filter(device=OuterRef("device"), occurred_at=OuterRef("occurred_at"),
                                      kind__in=("huddle_leave", "huddle_end"))
    joins = (events.filter(kind="huddle_join").filter(~Exists(simultaneous_exit)).annotate(next_at=Subquery(following.values("occurred_at")[:1]),
        next_kind=Subquery(following.values("kind")[:1])).order_by("occurred_at", "source_key"))
    active, hits = [], {}
    for user, start, next_at, next_kind in joins.values_list("actor_id", "occurred_at", "next_at", "next_kind").iterator():
        end = next_at if next_kind in ("huddle_leave", "huddle_end") else None
        if end is None or end <= start:
            continue
        active = [(other, until) for other, until in active if until > start]
        for other, _ in active:
            if other != user:
                hits.setdefault(other, start)
                hits.setdefault(user, start)
        active.append((user, end))
    return hits


def _qualifications(raw, badge, scope, source, community):
    if badge in ("chat.repo", "chat.pulse") and source.get("binding_from"):
        raw = raw.filter(source__binding_from=source["binding_from"])
    rows = raw.filter(source__subject_id=scope)
    if badge == "chat.channel":
        return _channel(raw, source, community)
    if badge == "chat.huddle":
        return _huddle(rows)
    if badge == "chat.thread":
        return _discussed(rows, "post", "reply", 3)
    if badge == "chat.forum":
        return _discussed(rows, "forum_post", "forum_comment", 2)
    if badge == "chat.workflow":
        return _discussed(rows, "workflow_create", "workflow_trigger", 3)
    if badge == "chat.canvas":
        first = _first(rows.filter(kind="canvas_create"))
        if first:
            edit = _first(rows.filter(kind="canvas_edit", occurred_at__gt=first["occurred_at"])
                          .exclude(actor_id=first["actor_id"]))
            if edit:
                # If owner provenance at the earliest timestamp is ambiguous,
                # avoid selecting a creator using an arbitrary event-id tie.
                if not rows.filter(kind="canvas_create").exclude(
                        actor_id=first["actor_id"]).exists():
                    return {first["actor_id"]: edit["occurred_at"]}
    elif badge == "chat.repo":
        rows = rows.filter(source__repo_coordinate=source["repo_coordinate"])
        pr = _first(rows.filter(kind="pr_open"))
        if pr:
            owner = source["repo_coordinate"].split(":", 2)[1]
            latest = rows.filter(kind__in=("pr_merge", "pr_reopen"), occurred_at__gte=pr["occurred_at"],
                                 metadata__signer__in=[owner, pr["metadata__signer"]]).order_by(
                "-occurred_at", "-source_key").values("kind", "actor_id", "occurred_at").first()
            if latest and latest["kind"] == "pr_merge" and latest["actor_id"] != pr["actor_id"]:
                return {pr["actor_id"]: latest["occurred_at"]}
    elif badge == "chat.pulse":
        comment = _first(raw.filter(kind="pulse_comment", source__event_id=scope))
        if comment:
            return {comment["actor_id"]: comment["occurred_at"]}
    return {}


RULES_BY_ACTION = {
    "huddle_join": ("huddle",), "huddle_leave": ("huddle",), "huddle_end": ("huddle",),
    "channel_create": ("channel",), "channel_join": ("channel",), "channel_archive": ("channel",),
    "post": ("thread", "channel"), "reply": ("thread", "channel"),
    "forum_post": ("forum",), "forum_comment": ("forum",), "canvas_create": ("canvas",), "canvas_edit": ("canvas",),
    "pulse_comment": ("pulse",), "workflow_create": ("workflow",), "workflow_trigger": ("workflow",),
    "pr_open": ("repo",), "pr_merge": ("repo",), "pr_reopen": ("repo",),
}


def _refresh(raw, fact):
    for name in RULES_BY_ACTION.get(fact.kind, ()):
        badge = f"chat.{name}"
        source = fact.source
        room = source["channel_id"]
        scope = (room if name == "channel" else source["event_id"] if name == "pulse" else source["subject_id"])
        # The prefix isolates subjects, including the same ID reused by two repos.
        coordinate = source.get("repo_coordinate", "") if name == "repo" else ""
        identity = "\n".join((badge, room, source["epoch"], scope, coordinate))
        binding_from = source.get("binding_from","") if name in ("repo","pulse") else ""
        if binding_from:
            identity += "\n" + binding_from
        prefix = f"relay-qual:{sha256(identity.encode()).hexdigest()}:"
        awarded = _qualifications(raw, badge, scope, source, fact.community)
        previous = VolunteerSourceReceipt.objects.filter(community=fact.community, source_key__startswith=prefix)
        previous.filter(status="recorded").exclude(actor_id__in=awarded).update(status="withdrawn", updated_at=timezone.now())
        evidence = {"channel_id": room, "epoch": source["epoch"]}
        if name == "repo":
            evidence["repo_coordinate"] = coordinate
        if name == "pulse":
            evidence.update(update_id=source["update_id"], root=source["subject_id"])
        evidence["scope_token"] = scope_token(room, source["epoch"], repo=coordinate,
            update=evidence.get("update_id"), root=evidence.get("root", ""), binding_from=binding_from)
        for member, when in awarded.items():
            row, new = VolunteerSourceReceipt.objects.get_or_create(
                community=fact.community, source_key=f"{prefix}{member}", defaults=dict(actor_id=member,
                    origin=QUALIFIED, kind=badge, occurred_at=when, status="recorded", source=evidence))
            if not new and (row.status != "recorded" or row.occurred_at != when):
                row.occurred_at, row.status = when, "recorded"
                row.save(update_fields=("occurred_at", "status", "updated_at"))



def native_qualifying(badge):
    """New grants require current scope and freshly verified dynamic source authority."""
    return VolunteerSourceReceipt.objects.filter(community=community_id(), origin=QUALIFIED, kind=badge,
        status="recorded", source__scope_token__in=permitted_scope_tokens(badge, fresh=True))


def native_retained(badge):
    """Existing holdings survive missing coverage. Only affirmative invalidation can revoke."""
    rows = VolunteerSourceReceipt.objects.filter(community=community_id(), origin=QUALIFIED, kind=badge, status="recorded")
    if badge == "chat.pulse":
        from startup_updates.models import MonthlyUpdateDraft
        from django.db.models.fields.json import KeyTextTransform
        from django.db.models.functions import Cast
        from django.db.models import BigIntegerField
        updates = MonthlyUpdateDraft.objects.filter(published_at__isnull=False, audience_visibility=["public"])
        rows = rows.annotate(public_update_id=Cast(KeyTextTransform("update_id","source"),BigIntegerField())).filter(
            public_update_id__in=updates.values("pk"))
    known = list(public_scopes())
    return rows.filter(Q(source__scope_token__in=permitted_scope_tokens(badge)) | ~Q(source__channel_id__in=known))


def retry_recently_restored_rooms(rooms):
    """Requeue earlier rows a mixed-provider live cursor could have passed during an outage."""
    if rooms:
        VolunteerSourceReceipt.objects.filter(
            Q(origin=QUALIFIED) | Q(origin__startswith=f"{RAW}:"), community=community_id(),status="recorded",
            source__channel_id__in=rooms).update(updated_at=timezone.now())


def public_room_posts(*, fresh=True):
    """Canonical member public post dates from independently active native room epochs."""
    rows = VolunteerSourceReceipt.objects.filter(community=community_id(), status="recorded",
        kind__in=("post","reply","forum_post","forum_comment"), actor__is_active=True)
    selected = Q(pk__in=[])
    scopes = fresh_public_scopes() if fresh else active_public_scopes()
    for room, (_, epoch) in scopes.items():
        selected |= Q(origin=f"{RAW}:{room}", source__epoch=epoch.isoformat())
    return rows.filter(selected)


def relay_rows(user_id):
    """Only the new structured badge facts/qualifications owned by this account."""
    return VolunteerSourceReceipt.objects.filter(
        Q(origin__startswith=f"{RAW}:", kind__in=KINDS) | Q(origin=QUALIFIED, kind__startswith="chat."),
        actor_id=user_id,
    )


def rebind_linked_native_member(alias_id, founder_id):
    """Fold native evidence and peer counts after the normal account-link proof succeeds."""
    community = community_id()
    if canonical_badge_member((alias_id, founder_id)) != founder_id:
        # A newly established link may reveal a staff member or a blocked
        # principal behind what looked like an eligible distinct participant.
        participants = VolunteerSourceReceipt.objects.filter(community=community, origin__startswith=f"{RAW}:",
            actor_id__in=(alias_id, founder_id), kind__in=RULES_BY_ACTION, status="recorded")
        participants = participants.exclude(kind__in=("channel_archive", "huddle_end", "huddle_leave"))
        for row in participants.order_by("origin", "pk").iterator(chunk_size=200):
            room, epoch = row.source["channel_id"], parse_datetime(row.source["epoch"])
            privacy = _lock_room(room)
            if participants.filter(pk=row.pk).update(status="ineligible", updated_at=timezone.now()):
                if privacy.cursor_at is None or privacy.cursor_at < epoch:
                    _refresh(_raw(room, epoch), row)
        return
    reconcile_account_evidence(alias_id, target_id=founder_id, community=community)
    # A previously external founder can now be known to own the startup via
    # the Slack principal, even if that principal never made a native post.
    comments = relay_rows(founder_id).filter(community=community, kind="pulse_comment", status="recorded")
    for comment in comments.order_by("origin", "pk").iterator(chunk_size=200):
        room = comment.source["channel_id"]
        _lock_room(room)
        if not _outside_startup(comment.source["update_id"], founder_id, comment.occurred_at):
            comments.filter(pk=comment.pk).update(status="ineligible", updated_at=timezone.now())
            _refresh(_raw(room, parse_datetime(comment.source["epoch"])), comment)


def reconcile_account_evidence(source_id, *, target_id=None, erase=None, community=None):
    """Merge device aliases or erase a member, then recalculate affected subjects.

    Erasure uses the owning account service's reviewed collector for each bounded
    batch. A removed moderator's withdrawal must still invalidate late evidence.
    """
    rows = relay_rows(source_id)
    if community is not None:
        rows = rows.filter(community=community)
    removed = 0
    facts = rows.exclude(origin=QUALIFIED)
    # Acquire each room lock in a common order. Moved/erased facts drop out
    # of the source queryset, so every loop advances without an offset.
    rooms = facts.order_by("community", "origin").values_list("community", "origin").distinct()
    for community, origin in rooms.iterator(chunk_size=200):
        room = origin.removeprefix(f"{RAW}:")
        privacy = _lock_room(room, community=community)
        records = facts.filter(community=community, origin=origin)
        while batch := list(records.order_by("pk")[:200]):
            if target_id is None:
                for row in batch:
                    if row.kind in ("retract", "channel_archive") and row.status == "recorded":
                        epoch = parse_datetime(row.source["epoch"])
                        raw = _raw(room, epoch, community=community)
                        _system_control(raw, row.source, row.metadata, row.occurred_at, community=community)
                removed += erase(batch)
            else:
                as_target = records.filter(pk__in=[row.pk for row in batch])
                no_longer_outside = [row.pk for row in batch if row.kind == "pulse_comment" and
                                     row.status == "recorded" and not _outside_startup(
                                         row.source["update_id"], target_id, row.occurred_at)]
                as_target.filter(pk__in=no_longer_outside).update(status="ineligible")
                as_target.update(actor_id=target_id, updated_at=timezone.now())
            changed = {}
            for row in batch:
                subject = row.source["event_id"] if row.kind == "pulse_comment" else row.source["subject_id"]
                changed[(row.source["epoch"], row.kind, subject, row.source.get("repo_coordinate"))] = row
            for (period, _, _, _), row in changed.items():
                epoch = parse_datetime(period)
                if privacy.cursor_at is None or privacy.cursor_at < epoch:
                    _refresh(_raw(room, epoch, community=community), row)

    # Finalize evidence only after the last source fact has been moved/erased.
    # Retain old evidence references on a merge. A collision remains audit-only.
    qualified = rows.filter(origin=QUALIFIED)
    while batch := list(qualified.order_by("pk")[:200]):
        if target_id is None:
            removed += erase(batch)
            continue
        for row in batch:
            prefix = row.source_key.rsplit(":", 1)[0]
            canonical = f"{prefix}:{target_id}"
            if not prefix.startswith("relay-qual:") or VolunteerSourceReceipt.objects.filter(
                    community=row.community, source_key=canonical).exists():
                canonical = f"relay-qual-merged:{row.pk}"
                row.status = "withdrawn"
            row.actor_id, row.source_key = target_id, canonical
            row.save(update_fields=("actor", "source_key", "status", "updated_at"))
    return removed
