"""Who may read a startup's Private Pulse updates, besides its team.

Founders invite people three ways: tap an MLAI mentor, tap a member at the
invite level, or type any email address. People without an MLAI account open
the update from a personal emailed link; nothing here ever signs anyone in.

Reading is decided in ``community_chat.startups.readers``. This module owns
the list, its links and its email outbox.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from . import membership
from .models import PulseShareDelivery as Delivery, PulseShareSuppression, StartupUpdateViewer as Viewer

logger = logging.getLogger(__name__)
User = get_user_model()

MESSAGE_KEY = "pulse_private_share"
TOKEN_SALT = "pulse-private-share-link"
COOKIE_SALT = "pulse-private-share-cookie"
COOKIE_NAME = "mlai_pulse_share"
LINK_MAX_AGE = timedelta(days=30)
COOKIE_MAX_AGE = timedelta(days=90)
MAX_EMAIL_INVITES_PER_DAY = 20
MAX_LIVE_EMAIL_GUESTS = 50
MAX_PEOPLE = 200
RESEND_COOLDOWN = timedelta(minutes=10)
NOTE_LIMIT = 200
LEASE = timedelta(minutes=2)
RETRY_WINDOW = timedelta(hours=23)
MAX_ATTEMPTS = 6
GROUPS = (Viewer.GROUP_MENTORS, Viewer.GROUP_LEVEL)


class ShareError(ValueError):
    """A refusal shown to the founder: ``code`` is stable, ``message`` is plain words."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def enabled():
    return bool(getattr(settings, "PULSE_PRIVATE_SHARING_ENABLED", False))


def min_level():
    try:
        return max(0, int(getattr(settings, "PULSE_INVITE_MIN_LEVEL", 10) or 0))
    except (TypeError, ValueError):
        return 10


def normalise_email(value):
    return str(value or "").strip().lower()


def email_hash(value):
    return hashlib.sha256(normalise_email(value).encode("utf-8")).hexdigest()


def mask_email(value):
    """``a•••@example.com``: enough for the invited person to recognise it."""
    local, _, domain = normalise_email(value).partition("@")
    if not local or not domain:
        return ""
    return f"{local[0]}•••@{domain}"


def display_name(user):
    """First name and last initial, never the email address."""
    first = (getattr(user, "first_name", "") or "").strip()
    last = (getattr(user, "last_name", "") or "").strip()
    if first and last:
        return f"{first} {last[0]}."
    return first or last or "MLAI member"


def avatar_url(user):
    return getattr(user, "avatar_url", None) or None


def live(organization):
    return Viewer.objects.filter(organization=organization, revoked_at__isnull=True)


# ---------------------------------------------------------------- who is who


def team_user_ids(organization):
    """Current teammates: shared-workspace members, else the owner and roster members."""
    workspace = membership.shared_workspace(organization)
    if workspace:
        return set(membership.active_memberships(workspace).values_list("user_id", flat=True))
    from .services import organization_owner_user_id
    from . import startup_team

    ids = set()
    owner = organization_owner_user_id(organization)
    if owner:
        ids.add(owner)
    config = startup_team._config(organization)
    roster = startup_team._roster(config) if config else None
    for row in (roster or {}).get("members", []):
        if isinstance(row, dict) and row.get("state") in {"active", "unconfirmed"} and type(row.get("user_id")) is int:
            ids.add(row["user_id"])
    return ids


def active_mentor_user_ids():
    from mentoring.models import MentorProfile

    return set(MentorProfile.objects.filter(is_active=True, user__is_active=True).values_list("user_id", flat=True))


def is_active_mentor(user):
    from mentoring.models import MentorProfile

    return bool(getattr(user, "pk", None)) and MentorProfile.objects.filter(
        user=user, is_active=True, user__is_active=True).exists()


def stored_level(user):
    """The member's stored v6 level, or None. Unknown never admits."""
    from community_chat.volunteer import ladder
    from community_chat.volunteer.access import community_id
    from community_chat.volunteer.models import VolunteerMemberState

    if not getattr(user, "pk", None):
        return None
    row = VolunteerMemberState.objects.filter(community=community_id(), user=user).values(
        "level", "level_policy").first()
    if not row or row["level_policy"] != ladder.VERSION or row["level"] is None:
        return None
    return row["level"]


def level_members():
    """(user, level) for members at or above the invite level, highest first."""
    from community_chat.volunteer import ladder
    from community_chat.volunteer.access import community_id
    from community_chat.volunteer.models import VolunteerMemberState

    threshold = min_level()
    if threshold <= 0:
        return []
    rows = (VolunteerMemberState.objects.filter(
        community=community_id(), level_policy=ladder.VERSION, level__gte=threshold, user__is_active=True,
    ).select_related("user").order_by("-level", "user__first_name", "user_id")[:MAX_PEOPLE])
    return [(row.user, row.level) for row in rows]


def at_invite_level(user):
    threshold = min_level()
    level = stored_level(user)
    return threshold > 0 and level is not None and level >= threshold


# ---------------------------------------------------------------- reads


def organizations_shared_with(user):
    """Organization ids whose Private updates this signed-in person may read."""
    if not enabled() or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return set()
    personal = Q(kind=Viewer.Kind.PERSON, user=user)
    email = normalise_email(getattr(user, "email", ""))
    if email and getattr(user, "email_verified_at", None) is not None:
        personal |= Q(kind=Viewer.Kind.EMAIL, email=email)
    groups = []
    if is_active_mentor(user):
        groups.append(Viewer.GROUP_MENTORS)
    if at_invite_level(user):
        groups.append(Viewer.GROUP_LEVEL)
    query = personal | (Q(kind=Viewer.Kind.GROUP, group__in=groups) if groups else Q(pk__in=[]))
    return set(Viewer.objects.filter(query, revoked_at__isnull=True).values_list("organization_id", flat=True))


def guest_may_read(viewer):
    """A link or cookie reader: only a live email or person row, on a live feature."""
    return bool(enabled() and viewer is not None and viewer.revoked_at is None
                and viewer.kind in (Viewer.Kind.EMAIL, Viewer.Kind.PERSON))


# ---------------------------------------------------------------- the panel


def _person(user, **extra):
    return {"personId": user.pk, "name": display_name(user), "avatarUrl": avatar_url(user), **extra}


def panel(organization, *, viewer_user):
    """Everything the founder's panel shows. Never includes another person's email,
    except addresses the founder typed themselves."""
    team_ids = team_user_ids(organization)
    team = [_person(user, isYou=user.pk == viewer_user.pk)
            for user in User.objects.filter(pk__in=team_ids, is_active=True).order_by("first_name", "pk")]
    rows = list(live(organization).select_related("user").order_by("invited_at", "pk"))
    people, emails, groups = [], [], []
    for row in rows:
        if row.kind == Viewer.Kind.PERSON and row.user and row.user.is_active:
            people.append(_person(row.user, viewerId=str(row.id), source=row.source,
                                  invitedAt=row.invited_at.isoformat()))
        elif row.kind == Viewer.Kind.EMAIL:
            emails.append({"viewerId": str(row.id), "email": row.email, "invitedAt": row.invited_at.isoformat(),
                           "openedAt": row.last_opened_at.isoformat() if row.last_opened_at else None})
        elif row.kind == Viewer.Kind.GROUP:
            groups.append({"viewerId": str(row.id), "group": row.group})
    return {
        "team": team, "people": people, "emails": emails, "groups": groups,
        "readerCount": reader_count(organization, team_ids=team_ids, rows=rows),
        "minLevel": min_level(), "canManage": True,
    }


def reader_count(organization, *, team_ids=None, rows=None):
    """People who can read a Private update now: team, invited, and live groups."""
    team_ids = set(team_ids if team_ids is not None else team_user_ids(organization))
    rows = rows if rows is not None else list(live(organization))
    users = set(team_ids)
    emails = set()
    for row in rows:
        if row.kind == Viewer.Kind.PERSON and row.user_id:
            users.add(row.user_id)
        elif row.kind == Viewer.Kind.EMAIL:
            emails.add(row.email)
        elif row.group == Viewer.GROUP_MENTORS:
            users |= active_mentor_user_ids()
        elif row.group == Viewer.GROUP_LEVEL:
            users |= {user.pk for user, _ in level_members()}
    return len(users) + len(emails)


def suggestions(organization, *, viewer_user):
    """Chips: active mentors (booked ones first) and members at the invite level."""
    from mentoring.models import MentorProfile, MentorSession

    team_ids = team_user_ids(organization)
    added = set(live(organization).filter(kind=Viewer.Kind.PERSON).values_list("user_id", flat=True))
    booked = set(MentorSession.objects.filter(founder_id__in=team_ids or {viewer_user.pk}).values_list(
        "mentor__user_id", flat=True)) if team_ids or viewer_user else set()
    mentors = []
    for profile in MentorProfile.objects.filter(is_active=True, user__is_active=True).select_related("user")[:MAX_PEOPLE]:
        user = profile.user
        if user.pk in team_ids:
            continue
        mentors.append(_person(user, headline=profile.headline or "", topics=list(profile.topics or [])[:5],
                               booked=user.pk in booked, added=user.pk in added))
    mentors.sort(key=lambda item: (not item["booked"], item["name"].casefold(), item["personId"]))
    mentor_ids = {item["personId"] for item in mentors}
    level = [_person(user, level=value, added=user.pk in added)
             for user, value in level_members() if user.pk not in team_ids and user.pk not in mentor_ids]
    return {"mentors": mentors, "levelMembers": level, "minLevel": min_level(),
            "mentorCount": len(mentors), "levelCount": len(level)}


def _offered_user_ids(organization):
    ids = active_mentor_user_ids() | {user.pk for user, _ in level_members()}
    return ids - team_user_ids(organization)


def _lock(organization):
    from organizations.models import Organization

    Organization.objects.select_for_update().get(pk=organization.pk)


def _clean_note(note):
    text = " ".join(str(note or "").split())
    if len(text) > NOTE_LIMIT:
        raise ShareError("note_too_long", f"Keep the note under {NOTE_LIMIT} characters.")
    return text


@transaction.atomic
def add_people(organization, *, actor, person_ids, note=""):
    """Add mentors or level members from the chips. Each gets one invite email."""
    note = _clean_note(note)
    try:
        wanted = {int(value) for value in person_ids}
    except (TypeError, ValueError):
        raise ShareError("invalid_person", "Choose people from the list.")
    if not wanted:
        raise ShareError("invalid_person", "Choose people from the list.")
    _lock(organization)
    if not wanted <= _offered_user_ids(organization):
        raise ShareError("invalid_person", "Choose people from the list.")
    if live(organization).count() + len(wanted) > MAX_PEOPLE:
        raise ShareError("too_many", f"A startup can share with up to {MAX_PEOPLE} people.")
    added = []
    existing = set(live(organization).filter(kind=Viewer.Kind.PERSON).values_list("user_id", flat=True))
    for user in User.objects.filter(pk__in=wanted - existing, is_active=True):
        row = Viewer.objects.create(organization=organization, kind=Viewer.Kind.PERSON, user=user,
                                    source="chip", note=note, invited_by=actor)
        _queue(row, update_id=0, key=f"invite:{row.pk}:1")
        added.append(row)
    return added


@transaction.atomic
def add_emails(organization, *, actor, emails, note=""):
    """Invite anyone by email. Never says whether an address has an MLAI account."""
    note = _clean_note(note)
    raw = emails if isinstance(emails, (list, tuple)) else str(emails or "").replace(";", ",").replace("\n", ",").split(",")
    addresses = []
    for value in raw:
        address = normalise_email(value)
        if not address:
            continue
        try:
            validate_email(address)
        except DjangoValidationError:
            raise ShareError("invalid_email", f"Check this address: {address[:80]}")
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise ShareError("invalid_email", "Add at least one email address.")
    _lock(organization)
    now = timezone.now()
    today = Viewer.objects.filter(organization=organization, kind=Viewer.Kind.EMAIL,
                                  invited_at__gte=now - timedelta(days=1)).count()
    if today + len(addresses) > MAX_EMAIL_INVITES_PER_DAY:
        raise ShareError("daily_limit", f"You can invite up to {MAX_EMAIL_INVITES_PER_DAY} email addresses a day.", 429)
    live_emails = live(organization).filter(kind=Viewer.Kind.EMAIL)
    if live_emails.count() + len(addresses) > MAX_LIVE_EMAIL_GUESTS:
        raise ShareError("too_many", f"A startup can share by email with up to {MAX_LIVE_EMAIL_GUESTS} addresses.")
    existing = set(live_emails.values_list("email", flat=True))
    added = []
    for address in addresses:
        if address in existing:
            continue
        row = Viewer.objects.create(organization=organization, kind=Viewer.Kind.EMAIL, email=address,
                                    source="email", note=note, invited_by=actor)
        _queue(row, update_id=0, key=f"invite:{row.pk}:1")
        added.append(row)
    return added


@transaction.atomic
def add_group(organization, *, actor, group):
    if group not in GROUPS:
        raise ShareError("invalid_group", "Choose mentors or members at the invite level.")
    if group == Viewer.GROUP_LEVEL and min_level() <= 0:
        raise ShareError("invalid_group", "This group is not available.")
    _lock(organization)
    row = live(organization).filter(kind=Viewer.Kind.GROUP, group=group).first()
    if row:
        return row
    return Viewer.objects.create(organization=organization, kind=Viewer.Kind.GROUP, group=group,
                                 source="group", invited_by=actor)


@transaction.atomic
def remove(organization, viewer_id):
    """Takes effect on the reader's next request, including emailed links."""
    try:
        row = live(organization).select_for_update().get(pk=viewer_id)
    except (Viewer.DoesNotExist, DjangoValidationError, ValueError):
        raise ShareError("not_found", "That person is not on the list.", 404)
    row.revoked_at = timezone.now()
    row.save(update_fields=["revoked_at"])
    Delivery.objects.filter(viewer=row, state=Delivery.State.QUEUED).update(state=Delivery.State.CANCELLED)
    return row


@transaction.atomic
def resend(organization, viewer_id):
    try:
        row = live(organization).select_for_update().get(pk=viewer_id)
    except (Viewer.DoesNotExist, DjangoValidationError, ValueError):
        raise ShareError("not_found", "That person is not on the list.", 404)
    if row.kind == Viewer.Kind.GROUP:
        raise ShareError("not_emailed", "Groups are not emailed.")
    now = timezone.now()
    if Delivery.objects.filter(viewer=row, created_at__gte=now - RESEND_COOLDOWN).exists():
        raise ShareError("too_soon", "That email was sent a few minutes ago. Try again shortly.", 429)
    count = Delivery.objects.filter(viewer=row, update_id=0).count()
    _queue(row, update_id=0, key=f"invite:{row.pk}:{count + 1}")
    return row


# ---------------------------------------------------------------- links


def make_link_token(viewer, *, update_id=0):
    """A personal link for one email or person row. Verified without storing it."""
    return signing.dumps({"v": str(viewer.pk), "g": viewer.token_generation, "u": int(update_id or 0)},
                         salt=TOKEN_SALT, compress=False)


def read_link_token(token):
    """Return (viewer, update_id, state) with state ok, expired or invalid.

    ``expired`` still names the viewer, so the reader can ask for a fresh link
    to the invited address only.
    """
    try:
        data = signing.loads(token, salt=TOKEN_SALT, max_age=LINK_MAX_AGE)
        state = "ok"
    except signing.SignatureExpired:
        try:
            data = signing.loads(token, salt=TOKEN_SALT)
        except signing.BadSignature:
            return None, 0, "invalid"
        state = "expired"
    except signing.BadSignature:
        return None, 0, "invalid"
    if not isinstance(data, dict):
        return None, 0, "invalid"
    viewer = Viewer.objects.select_related("organization", "user").filter(pk=data.get("v")).first() \
        if _uuid(data.get("v")) else None
    if viewer is None or viewer.token_generation != data.get("g") or not guest_may_read(viewer):
        return None, 0, "invalid"
    update_id = data.get("u") if type(data.get("u")) is int else 0
    return viewer, update_id, state


def make_cookie(viewer):
    return signing.dumps({"v": str(viewer.pk), "g": viewer.token_generation}, salt=COOKIE_SALT, compress=False)


def read_cookie(value):
    try:
        data = signing.loads(value or "", salt=COOKIE_SALT, max_age=COOKIE_MAX_AGE)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict) or not _uuid(data.get("v")):
        return None
    viewer = Viewer.objects.select_related("organization", "user").filter(pk=data["v"]).first()
    if viewer is None or viewer.token_generation != data.get("g") or not guest_may_read(viewer):
        return None
    return viewer


def _uuid(value):
    import uuid

    try:
        uuid.UUID(str(value))
        return True
    except (TypeError, ValueError):
        return False


def mark_opened(viewer):
    now = timezone.now()
    Viewer.objects.filter(pk=viewer.pk, first_opened_at__isnull=True).update(first_opened_at=now)
    Viewer.objects.filter(pk=viewer.pk).update(last_opened_at=now)


@transaction.atomic
def renew(viewer):
    """Email a fresh link to the invited address only, at most every 10 minutes."""
    now = timezone.now()
    if Delivery.objects.filter(viewer=viewer, created_at__gte=now - RESEND_COOLDOWN).exists():
        return False
    count = Delivery.objects.filter(viewer=viewer, update_id=0).count()
    _queue(viewer, update_id=0, key=f"renew:{viewer.pk}:{count + 1}")
    return True


def mute(viewer):
    Viewer.objects.filter(pk=viewer.pk, emails_muted_at__isnull=True).update(emails_muted_at=timezone.now())
    Delivery.objects.filter(viewer=viewer, state=Delivery.State.QUEUED).update(state=Delivery.State.CANCELLED)


def suppress(address):
    PulseShareSuppression.objects.get_or_create(email_sha256=email_hash(address))
    Delivery.objects.filter(state=Delivery.State.QUEUED).filter(
        Q(viewer__email=normalise_email(address)) | Q(viewer__user__email__iexact=normalise_email(address)),
    ).update(state=Delivery.State.CANCELLED)


def suppressed(address):
    return PulseShareSuppression.objects.filter(email_sha256=email_hash(address)).exists()


def recipient(viewer):
    if viewer.kind == Viewer.Kind.EMAIL:
        return viewer.email
    if viewer.kind == Viewer.Kind.PERSON and viewer.user and viewer.user.is_active:
        return normalise_email(viewer.user.email)
    return ""


# ---------------------------------------------------------------- outbox


def _queue(viewer, *, update_id, key):
    now = timezone.now()
    try:
        with transaction.atomic():
            Delivery.objects.get_or_create(key=key[:120], defaults={
                "viewer": viewer, "update_id": update_id, "created_at": now, "available_at": now})
    except IntegrityError:
        pass


def queue_update_emails(draft):
    """After a Private update is approved, tell each person invited one by one.

    Groups are never emailed. The key makes it one email per person per update,
    however often the founder re-saves.
    """
    if not enabled():
        return 0
    count = 0
    rows = live(draft.organization).filter(kind__in=(Viewer.Kind.PERSON, Viewer.Kind.EMAIL),
                                           emails_muted_at__isnull=True)
    for row in rows:
        _queue(row, update_id=draft.pk, key=f"update:{row.pk}:{draft.pk}")
        count += 1
    return count


def sending_enabled():
    from system_email import transport_resend
    from .startup_invite_email import frontend_origin

    return bool(enabled() and frontend_origin() and transport_resend.api_key() and transport_resend.from_address())


@transaction.atomic
def _claim(now):
    rows = Delivery.objects.filter(
        Q(state=Delivery.State.QUEUED, available_at__lte=now)
        | Q(state=Delivery.State.SENDING, leased_at__lte=now - LEASE),
    ).order_by("available_at", "pk")
    if connection.features.has_select_for_update_skip_locked:
        rows = rows.select_for_update(skip_locked=True)
    row = rows.first()
    if row:
        row.state = Delivery.State.SENDING
        row.leased_at = now
        row.attempts += 1
        row.save(update_fields=["state", "leased_at", "attempts"])
    return row


def _finish(row, state, *, available_at=None):
    changes = {"state": state, "leased_at": None}
    if available_at:
        changes["available_at"] = available_at
    Delivery.objects.filter(pk=row.pk, leased_at=row.leased_at).update(**changes)


def _deliver(row, now):
    from system_email import api
    from system_email.render import SystemEmailContextError
    from system_email.transport_resend import SystemEmailError
    from .share_email import template_context

    viewer = Viewer.objects.select_related("organization", "user", "invited_by").filter(pk=row.viewer_id).first()
    address = recipient(viewer) if viewer else ""
    if (viewer is None or viewer.revoked_at or not guest_may_read(viewer) or not address
            or (row.update_id and viewer.emails_muted_at) or suppressed(address)):
        _finish(row, Delivery.State.CANCELLED)
        return
    if now >= row.created_at + RETRY_WINDOW:
        _finish(row, Delivery.State.FAILED)
        return
    try:
        context = template_context(viewer, update_id=row.update_id, renewal=row.key.startswith("renew:"))
    except LookupError:
        _finish(row, Delivery.State.CANCELLED)
        return
    try:
        api.send(MESSAGE_KEY, to=address, context=context, idempotency_key=f"pulse-share/{row.key}",
                 reply_to=context.get("reply_to", ""), unsubscribe_url=context["stop_url"],
                 user_id=viewer.user_id)
    except SystemEmailError as error:
        if error.retryable and row.attempts < MAX_ATTEMPTS:
            _finish(row, Delivery.State.QUEUED, available_at=now + timedelta(minutes=2 ** row.attempts))
        else:
            _finish(row, Delivery.State.FAILED)
    except SystemEmailContextError:
        _finish(row, Delivery.State.FAILED)
    else:
        _finish(row, Delivery.State.SENT)


def process_due(limit=25):
    """Drain a bounded batch on one worker tick."""
    if not sending_enabled():
        return 0
    count = 0
    for _ in range(limit):
        now = timezone.now()
        row = _claim(now)
        if row is None:
            break
        try:
            _deliver(row, now)
        except Exception:
            logger.exception("pulse_share_delivery_failed delivery=%s", row.pk)
            _finish(row, Delivery.State.QUEUED, available_at=now + timedelta(minutes=5))
        count += 1
    return count
