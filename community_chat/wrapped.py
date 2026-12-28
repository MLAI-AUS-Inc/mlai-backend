"""MLAI Wrapped self-serve: who may opt in, consent, the request's life and its media.

A member opts in with one photo and two separate consent choices. An operator
makes the video by hand and uploads it through the admin functions below, or,
while ``COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED`` is on, a media-intel show
makes it (``wrapped_media_intel``) with the same states and member-facing
shapes. The contract for clients is ``docs/community-chat-wrapped.md``.

Storage I/O stays outside database transactions. Before an object is written,
its prefix is recorded in ``WrappedCleanup``; the record is removed only when a
request row owns the object, so a crash in between never strands a photo.
"""

from __future__ import annotations

import io
import logging
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from . import wrapped_media_intel as maker
from . import wrapped_storage as store
from .onboarding_models import CommunityMemberConsent
from .wrapped_models import (
    MEDIA_INTEL, SHOW_CLEANUP, UNCONFIRMED_START, WrappedCleanup, WrappedEvent, WrappedRequest,
)
from .wrapped_snapshot import display_name, member_snapshot, stat_cards

logger = logging.getLogger(__name__)
State = WrappedRequest.State

# The draft wording approved for the committee and volunteer pilot. It needs a
# legal check before Wrapped opens to all members. Change the version with the words.
CONSENT_VERSION = "wrapped-2026-pilot-1"
PHOTO_MATCH = "wrapped_photo_match"
PIXEL_CHARACTER = "wrapped_pixel_character"
CONSENT = {
    "version": CONSENT_VERSION,
    "title": "Make my MLAI Wrapped",
    "items": [
        {
            "key": "photo_match", "required": True,
            "text": "Use my photo to find me in MLAI event photos from 2026 and make my Wrapped video. "
                    "My photo is deleted once the video is made.",
        },
        {
            "key": "pixel_character", "required": False,
            "text": "Optional: also turn me into a pixel character. This sends my photo to OpenAI to draw it.",
        },
    ],
    "notice": "Your video is private until you share it. It can include group photos from MLAI events. "
              "The MLAI team can see it to help you. You can delete it at any time.",
}

MIB = 1024 * 1024
PHOTO_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png"}
MAX_PHOTO_BYTES = 8 * MIB
CLIENT_PHOTO_SIDE = 2048
MAX_PHOTO_SIDE = 4096
MIN_PHOTO_SIDE = 64
MAX_ATTEMPTS = 3
VIDEO_TYPE = "video/mp4"
POSTER_TYPE = "image/jpeg"
MAX_VIDEO_BYTES = 200 * MIB
MAX_POSTER_BYTES = 5 * MIB
MAX_SIDE = 8192

MEDIA_LINK = timedelta(minutes=15)
SELFIE_LINK = timedelta(minutes=5)
UPLOAD_LINK = timedelta(minutes=15)
ORPHAN_DELAY = timedelta(hours=2)
REPLACED_DELAY = timedelta(minutes=30)
REPORT_ALERT_GAP = timedelta(hours=1)

# Seconds a client waits before asking again, per working state.
POLL = {State.MATCHING: 5, State.MAKING: 5, State.QUEUED: 30, State.NEEDS_ATTENTION: 30}
LABELS = {
    State.MATCHING: "Finding you in event photos…",
    State.NEEDS_PHOTO: "We need another photo of you.",
    State.CONFIRM: "Is this you?",
    State.QUEUED: "You're in the queue. We're making your Wrapped.",
    State.MAKING: "Making your video…",
    State.READY: "Your Wrapped is ready.",
    State.NEEDS_ATTENTION: "The MLAI team is taking a look.",
    State.FAILED: "We couldn't make your Wrapped.",
}
FAILURE_MESSAGES = {
    # Why a media-intel show waits for an admin (``wrapped_media_intel``).
    "weak_match": "We're not sure that's you, so the MLAI team is taking a look. A clearer photo of you may help.",
    "claimed": "Someone else's Wrapped already uses these photos, so the MLAI team is taking a look.",
    "could_not_start": "We couldn't start your Wrapped, so the MLAI team is taking a look.",
    "photo_unusable": "We couldn't use that photo. Try one where your face is clear and you're the only person.",
    "photo_expired": "We didn't get to your Wrapped in time, so your photo was deleted. Add it again to continue.",
    "not_found_in_photos": "We couldn't find you in this year's event photos.",
    "could_not_make": "We couldn't make your Wrapped. You can try again.",
}
# States the member may send a photo from, besides having no live request. A media-intel show waiting
# on an owner for a weak match also takes a clearer photo (``_takes_a_photo``).
RESTARTABLE = {State.FAILED, State.NEEDS_PHOTO}
# States an operator may set, and the failure code each defaults to.
OPERATOR_STATES = {
    State.QUEUED: "", State.MAKING: "", State.NEEDS_ATTENTION: "",
    State.NEEDS_PHOTO: "photo_unusable", State.FAILED: "could_not_make",
}
# Waiting states that cannot continue once the photo has been deleted.
NEEDS_THE_PHOTO = {State.MATCHING, State.CONFIRM, State.QUEUED, State.NEEDS_ATTENTION}
COMMITTEE_ROLES = ("committee", "portfolio_lead", "admin")
OPERATOR_ROLES = {"admin", "superuser"}


class WrappedError(Exception):
    """A refusal the client can act on: ``{"error": code, "detail": ...}``."""

    def __init__(self, code, detail, status=400, **extra):
        super().__init__(code)
        self.code, self.detail, self.status, self.extra = code, detail, status, extra


def _unavailable():
    return WrappedError("wrapped_unavailable", "MLAI Wrapped isn't available for your account yet.", 404)


def _wrong_state(state):
    return WrappedError("wrong_state", "That isn't possible right now.", 409, state=state)


def _invalid(detail="That request isn't valid."):
    return WrappedError("invalid_request", detail, 400)


# ------------------------------------------------------------------ rollout

def year():
    return int(getattr(settings, "COMMUNITY_CHAT_WRAPPED_YEAR", 2026))


def _ids(name):
    value = getattr(settings, name, "") or ""
    if isinstance(value, str):
        value = value.split(",")
    return {str(item).strip() for item in value if str(item).strip()}


def enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_WRAPPED_ENABLED", False))


def _is_committee(user):
    from roo.models import PointsAdmin

    linked = Q(user_id=user.pk)
    if getattr(user, "slack_id", None):
        linked |= Q(slack_user_id=user.slack_id)
    return bool(user.is_superuser) or PointsAdmin.objects.filter(
        linked, is_active=True, role__in=COMMITTEE_ROLES,
    ).exists()


def _is_volunteer(user):
    from .volunteer.access import community_id
    from .volunteer.models import VolunteerAttendance, VolunteerRecognition

    scope = community_id()
    return (
        VolunteerRecognition.objects.filter(community=scope, user_id=user.pk, status="approved").exists()
        or VolunteerAttendance.objects.filter(community=scope, user_id=user.pk).exists()
    )


def in_audience(user):
    """Whether this account is in the current rollout. The switch is checked separately."""
    if str(user.pk) in _ids("COMMUNITY_CHAT_WRAPPED_ACCOUNT_IDS"):
        return True
    audience = getattr(settings, "COMMUNITY_CHAT_WRAPPED_AUDIENCE", "pilot")
    if audience == "members":
        return True
    return audience == "pilot" and (_is_committee(user) or _is_volunteer(user))


def available(user, row):
    """Whether the member may opt in and share. A live request for the year keeps them in when the audience narrows."""
    return enabled() and (
        in_audience(user) or (row is not None and row.year == year() and row.state != State.WITHDRAWN)
    )


def is_operator(user):
    """Who may see a member's photo and upload their video: admins."""
    from roo.permissions import mlai_admin_role

    return mlai_admin_role(user) in OPERATOR_ROLES


# -------------------------------------------------------------- small helpers

def current(user, *, lock=False):
    """The member's request for the year: the live one, else the newest tombstone."""
    rows = WrappedRequest.objects.filter(user_id=user.pk, year=year())
    if lock:
        rows = rows.select_for_update()
    rows = sorted(rows, key=lambda row: (row.state != State.WITHDRAWN, row.created_at), reverse=True)
    return rows[0] if rows else None


def reachable(user, *, lock=False):
    """The request the member can see, stop sharing and delete, whatever the switch, audience or year.

    This year's live request; else their newest live one from an earlier year,
    whose public link may still be served; else this year's newest tombstone.
    """
    row = current(user, lock=lock)
    if row is not None and row.state != State.WITHDRAWN:
        return row
    rows = WrappedRequest.objects.filter(user_id=user.pk, year__lt=year()).exclude(state=State.WITHDRAWN)
    if lock:
        rows = rows.select_for_update()
    return rows.order_by("-year", "-created_at").first() or row


def _lock_user(user):
    return get_user_model().objects.select_for_update().get(pk=user.pk)


def _event(row, kind, actor=None, **detail):
    WrappedEvent.objects.create(request=row, actor=actor, kind=kind, detail=detail)


def _schedule(prefix, delay=timedelta(0)):
    WrappedCleanup.objects.update_or_create(prefix=prefix, defaults={"due": timezone.now() + delay})


def _folder(ref):
    """The cleanup prefix an object reference lives under."""
    return ref["key"].rsplit("/", 1)[0] + "/"


def _retention():
    return timedelta(hours=max(1, int(getattr(settings, "COMMUNITY_CHAT_WRAPPED_SELFIE_RETENTION_HOURS", 24))))


def share_base():
    base = getattr(settings, "COMMUNITY_CHAT_WRAPPED_SHARE_BASE_URL", "") or getattr(
        settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "https://chat.mlai.au"
    return str(base).rstrip("/")


def share_url(code):
    return f"{share_base()}/wrapped/{code}"


def caption(row):
    return f"My MLAI Wrapped {row.year} is here. Make your own with MLAI."


def _record_consent(user, purpose, granted, source):
    """Append evidence when the choice or the wording changed since the last record."""
    previous = CommunityMemberConsent.objects.filter(user_id=user.pk, purpose=purpose).order_by("-pk").first()
    if previous and previous.granted == granted and previous.policy_version == CONSENT_VERSION:
        return
    if previous is None and not granted:
        # Nothing was ever given, so there is nothing to refuse or withdraw.
        return
    CommunityMemberConsent.objects.create(
        user_id=user.pk, purpose=purpose, granted=granted, policy_version=CONSENT_VERSION, source=source[:64],
    )


# ------------------------------------------------------------ member status

def _failure(row):
    if row is None or row.state not in (State.NEEDS_PHOTO, State.NEEDS_ATTENTION, State.FAILED) or not row.failure_code:
        return None
    return {"code": row.failure_code, "message": row.failure_message or FAILURE_MESSAGES.get(row.failure_code, "")}


def _video(row):
    if row.state != State.READY or not row.video or not row.poster:
        return None
    expiry = timezone.now() + MEDIA_LINK
    filename = f"mlai-wrapped-{row.year}.mp4"
    return {
        "url": store.sign(row.video, expiry),
        "download_url": store.sign(row.video, expiry, download_as=filename),
        "poster_url": store.sign(row.poster, expiry),
        "content_type": row.video.get("content_type", VIDEO_TYPE),
        "size_bytes": row.video.get("size_bytes"),
        "filename": filename,
        "expires_at": expiry,
    }


def status(user, row=None, *, load=True):
    """The one object every member endpoint answers with."""
    if row is None and load:
        row = reachable(user)
    state = row.state if row is not None else "none"
    live = row is not None and state != State.WITHDRAWN
    shown, label = maker.member_view(row if live else None)
    return {
        "available": available(user, row),
        "year": row.year if live else year(),
        "state": state,
        "working": state in POLL,
        "poll_after_seconds": POLL.get(state),
        "progress_label": label or LABELS.get(state, ""),
        "name": row.display_name if live else "",
        "character": bool(live and row.character),
        "consent": CONSENT,
        "photo": {
            "content_types": sorted(PHOTO_TYPES.values()),
            "max_bytes": MAX_PHOTO_BYTES,
            "max_dimension": CLIENT_PHOTO_SIDE,
            "attempts": row.attempts if live else 0,
            "max_attempts": MAX_ATTEMPTS,
        },
        "stats": stat_cards(row.stats) if live else [],
        "badges": list(row.badges or []) if live else [],
        **shown,
        "video": _video(row) if live else None,
        "share": {
            "public": bool(live and row.share_code),
            "url": share_url(row.share_code) if live and row.share_code else None,
            "caption": caption(row) if live else f"My MLAI Wrapped {year()} is here. Make your own with MLAI.",
        },
        "failure": _failure(row),
        "requested_at": row.created_at if row is not None else None,
        "updated_at": row.updated_at if row is not None else None,
    }


# ------------------------------------------------------------------- photo

def clean_photo(upload):
    """Return (bytes, content type) of a re-encoded JPEG or PNG with its metadata removed."""
    if upload is None:
        raise WrappedError("photo_required", "Add a photo of you to continue.")
    too_large = WrappedError("photo_too_large", "That photo is too large. Send one under 8 MB.", 413)
    invalid = WrappedError("photo_invalid", "That photo couldn't be read. Send a JPEG or PNG.")
    if (getattr(upload, "size", 0) or 0) > MAX_PHOTO_BYTES:
        raise too_large
    raw = upload.read(MAX_PHOTO_BYTES + 1)
    if len(raw) > MAX_PHOTO_BYTES:
        raise too_large
    if not raw:
        raise WrappedError("photo_required", "Add a photo of you to continue.")
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw)) as picture:
            kind = "JPEG" if picture.format == "MPO" else picture.format
            # Checked from the header, before any pixel is decoded.
            if kind not in PHOTO_TYPES or max(picture.size) > MAX_PHOTO_SIDE or min(picture.size) < MIN_PHOTO_SIDE:
                raise invalid
            picture.load()
            upright = ImageOps.exif_transpose(picture)
            out = io.BytesIO()
            if kind == "JPEG":
                clean = upright.convert("RGB")
            else:
                clean = upright if upright.mode in ("RGB", "RGBA", "L") else upright.convert("RGBA")
            clean.info = {}
            clean.save(out, kind, **({"quality": 92} if kind == "JPEG" else {}))
    except WrappedError:
        raise
    except Exception:
        raise invalid from None
    return out.getvalue(), PHOTO_TYPES[kind]


def _takes_a_photo(row):
    """Whether a live request is waiting for (another) photo from the member."""
    return row.state in RESTARTABLE or (
        row.state == State.NEEDS_ATTENTION and row.maker == MEDIA_INTEL and row.show_id is not None
        and row.failure_code == "weak_match"
    )


def _check_startable(row):
    if row is None or row.state == State.WITHDRAWN:
        return
    if not _takes_a_photo(row):
        raise _wrong_state(row.state)
    if row.state != State.FAILED and row.attempts >= MAX_ATTEMPTS and row.failure_code != "photo_expired":
        raise WrappedError(
            "photo_attempts_exhausted",
            "We've tried a few photos without luck. Ask the MLAI team for a hand.", 409,
        )


def start(user, *, photo, consent_version, photo_match, pixel_character, client_id="", platform=""):
    """Opt in, or send another photo. Returns the request row."""
    row = current(user)
    if not available(user, row):
        raise _unavailable()
    if consent_version != CONSENT_VERSION:
        raise WrappedError(
            "consent_version_changed", "The wording has changed. Please read it and choose again.", 409,
            consent=CONSENT,
        )
    if photo_match is not True:
        raise WrappedError("consent_required", "Tick the first box to make your Wrapped.")
    _check_startable(row)
    data, content_type = clean_photo(photo)

    reused = row is not None and row.state != State.WITHDRAWN
    request_id = row.pk if reused else uuid.uuid4()
    folder = store.selfie_prefix(request_id, secrets.token_hex(8))
    _schedule(folder, ORPHAN_DELAY)
    ref = store.put(folder + "photo", io.BytesIO(data), content_type)
    ref.update(content_type=content_type, size_bytes=len(data))

    now = timezone.now()
    purge_after = []
    with transaction.atomic():
        _lock_user(user)
        row = current(user, lock=True)
        _check_startable(row)
        if (row.pk if row is not None and row.state != State.WITHDRAWN else None) != (request_id if reused else None):
            # The request changed while the photo was uploading. The scheduled cleanup removes it.
            raise _wrong_state(row.state if row is not None else "none")
        fresh = not reused or row.state == State.FAILED
        # A photo we deleted at its deadline was never judged, so it is not a failed try.
        counted = 0 if reused and row.failure_code == "photo_expired" else 1
        if not reused:
            row = WrappedRequest(id=request_id, user_id=user.pk, year=year())
        elif row.selfie:
            _schedule(_folder(row.selfie))
        if fresh:
            # A failed request starts over with whichever maker is switched on now.
            ended = maker._end_show(row, "restarted")
            if ended:
                purge_after.append(ended)
            row.maker = MEDIA_INTEL if maker.enabled() else ""
        elif ((row.show_id or (row.show or {}).get(UNCONFIRMED_START))
              and row.character != bool(pixel_character)):
            # A show keeps the character consent it started with, so a changed tick needs a new show; also when
            # a start's answer was lost, as media-intel may hold that show.
            purge_after.append(maker._end_show(row, "consent_changed"))
        if not row.show_id:
            # Nothing to carry over, such as earlier refusals to start, once a new photo comes; except that a
            # start whose answer was lost must still be withdrawn when this request ends.
            row.show = {UNCONFIRMED_START: True} if (row.show or {}).get(UNCONFIRMED_START) else None
        by_media_intel = row.maker == MEDIA_INTEL
        row.state = State.MATCHING if by_media_intel else State.QUEUED
        row.sync_after = now if by_media_intel else None
        row.display_name = display_name(user)
        row.character = bool(pixel_character)
        row.consent_version = CONSENT_VERSION
        row.attempts = 1 if fresh else row.attempts + counted
        row.selfie, row.selfie_expires_at = ref, now + _retention()
        row.failure_code = row.failure_message = ""
        # media-intel makes it unattended: admins hear only when a show waits for them.
        row.alert_due = "" if by_media_intel else "new" if fresh else "photo"
        if fresh:
            row.stats, row.badges, row.snapshot_at = None, [], None
        row.save()
        WrappedCleanup.objects.filter(prefix=folder).delete()
        source = client_id or platform or "mlai_chat"
        _record_consent(user, PHOTO_MATCH, True, source)
        _record_consent(user, PIXEL_CHARACTER, bool(pixel_character), source)
        _event(row, "started" if fresh else "photo_sent", actor=user, platform=platform, client_id=client_id,
               character=bool(pixel_character), attempt=row.attempts, consent_version=CONSENT_VERSION)
    logger.info("Wrapped %s: account %s sent photo %s (%s)", row.pk, user.pk, row.attempts, platform or "unknown")
    for prefix in purge_after:
        purge(prefix)
    if row.snapshot_at is None:
        refresh_snapshot(row.pk)
    if row.maker == MEDIA_INTEL:
        try:
            maker.forward(row.pk)
        except Exception:
            # The worker sends it on its next pass.
            logger.exception("Wrapped %s: sending the photo to media-intel failed", row.pk)
    deliver_alert(row.pk)
    return WrappedRequest.objects.get(pk=row.pk)


def confirm(user, *, people, exclude_photos, make=False):
    """The member's "Is this you?" answers and photo choices. Only a media-intel show asks for them."""
    row = current(user)
    if not available(user, row):
        raise _unavailable()
    for values in (people, exclude_photos):
        if not isinstance(values, list) or len(values) > 500 or not all(
            isinstance(value, str) and 0 < len(value) <= 64 for value in values
        ):
            raise _invalid()
    if make not in (True, False):
        raise _invalid("Say whether to make the video now.")
    if not maker.is_media_intel(row):
        raise _wrong_state(row.state if row is not None else "none")
    return maker.confirm(user, people=people, exclude_photos=exclude_photos, make=make)


def thumbnail(user, number):
    """One picture of the confirm step, as (bytes, content type)."""
    row = current(user)
    if not available(user, row):
        raise _unavailable()
    if not maker.is_media_intel(row):
        raise WrappedError("photo_not_found", "That photo isn't available.", 404)
    return maker.thumbnail(row, number)


def share(user, *, public):
    if public not in (True, False):
        raise _invalid("Say whether the link is on or off.")
    with transaction.atomic():
        _lock_user(user)
        row = current(user, lock=True) if public else reachable(user, lock=True)
        if public and not available(user, row):
            raise _unavailable()
        if row is None or row.state != State.READY or not row.video or not row.poster:
            raise _wrong_state(row.state if row is not None else "none")
        if public and not row.share_code:
            for _ in range(5):
                row.share_code, row.shared_at = secrets.token_urlsafe(12), timezone.now()
                try:
                    with transaction.atomic():
                        row.save(update_fields=("share_code", "shared_at", "updated_at"))
                    break
                except IntegrityError:
                    continue
            else:
                raise WrappedError("storage_unavailable", "Couldn't create the link. Please try again.", 503)
            _event(row, "share_on", actor=user)
        elif not public and row.share_code:
            row.share_code, row.shared_at = None, None
            row.save(update_fields=("share_code", "shared_at", "updated_at"))
            _event(row, "share_off", actor=user)
    logger.info("Wrapped %s: account %s turned sharing %s", row.pk, user.pk, "on" if public else "off")
    return row


def withdraw(user, *, client_id="", platform=""):
    """Delete the member's Wrapped. Works whatever the switch, the audience or the year."""
    with transaction.atomic():
        _lock_user(user)
        row = reachable(user, lock=True)
        if row is None or row.state == State.WITHDRAWN:
            return row
        _schedule(store.prefix(row.pk))
        ended = maker._end_show(row, "withdrawn")
        row.state = State.WITHDRAWN
        row.withdrawn_at = timezone.now()
        row.selfie = row.selfie_expires_at = row.video = row.poster = row.upload = None
        row.stats, row.badges, row.snapshot_at = None, [], None
        row.share_code = row.shared_at = None
        row.display_name = row.failure_code = row.failure_message = row.alert_due = ""
        row.character = False
        row.save()
        source = client_id or platform or "mlai_chat"
        _record_consent(user, PHOTO_MATCH, False, source)
        _record_consent(user, PIXEL_CHARACTER, False, source)
        _event(row, "withdrawn", actor=user, platform=platform, client_id=client_id)
    logger.info("Wrapped %s: account %s withdrew", row.pk, user.pk)
    purge(store.prefix(row.pk))
    if ended:
        purge(ended)
    return row


# ------------------------------------------------------------------- admin

def _not_found():
    return WrappedError("not_found", "No such Wrapped request.", 404)


def _get(request_id, *, lock=False):
    rows = WrappedRequest.objects.select_related("user")
    if lock:
        rows = WrappedRequest.objects.select_for_update()
    row = rows.filter(pk=request_id).first()
    if row is None:
        raise _not_found()
    return row


def _photo_on_file(row):
    """Whether the photo may still be read: stored, and not past its deletion deadline."""
    return bool(row.selfie) and (row.selfie_expires_at is None or row.selfie_expires_at > timezone.now())


def admin_request(row):
    selfie = row.selfie or {}
    return {
        "id": str(row.pk),
        "year": row.year,
        "state": row.state,
        "name": row.display_name,
        "profile_id": str(row.user.community_chat_profile_id),
        "character": row.character,
        "consent_version": row.consent_version,
        "attempts": row.attempts,
        "selfie": {
            "available": _photo_on_file(row),
            "content_type": selfie.get("content_type"),
            "size_bytes": selfie.get("size_bytes"),
            "delete_by": row.selfie_expires_at,
        },
        "stats": row.stats,
        "badges": list(row.badges or []),
        "has_video": bool(row.video and row.poster),
        "maker": "media_intel" if row.maker == MEDIA_INTEL else "operator",
        "show": {
            "id": str(row.show_id), "state": (row.show or {}).get("state"), "reason": (row.show or {}).get("reason"),
        } if row.show_id else None,
        "share": {
            "public": bool(row.share_code), "views": row.share_views,
            "invite_clicks": row.invite_clicks, "reports": row.reports,
        },
        "failure": {"code": row.failure_code, "message": row.failure_message} if row.failure_code else None,
        "requested_at": row.created_at,
        "updated_at": row.updated_at,
        "ready_at": row.ready_at,
    }


def admin_list(*, states=(), for_year=None, limit=50, after=None):
    for_year = for_year or year()
    if after:
        try:
            after = uuid.UUID(str(after))
        except ValueError:
            raise _invalid("Unknown request to continue after.") from None
    known = set(State.values)
    if any(state not in known for state in states):
        raise _invalid("Unknown state.")
    scope = WrappedRequest.objects.filter(year=for_year)
    counts = dict(scope.values("state").annotate(total=Count("pk")).values_list("state", "total"))
    rows = scope.select_related("user").order_by("created_at", "pk")
    if states:
        rows = rows.filter(state__in=states)
    if after:
        anchor = scope.filter(pk=after).values_list("created_at", flat=True).first()
        if anchor is None:
            raise _invalid("Unknown request to continue after.")
        rows = rows.filter(Q(created_at__gt=anchor) | Q(created_at=anchor, pk__gt=after))
    page = list(rows[:limit + 1])
    more = len(page) > limit
    page = page[:limit]
    return {
        "requests": [admin_request(row) for row in page],
        "counts": counts,
        "next_after": str(page[-1].pk) if more else None,
    }


def admin_detail(request_id):
    row = _get(request_id)
    events = [
        {
            "kind": event.kind, "at": event.created_at, "detail": event.detail,
            "actor": None if event.actor_id is None else ("member" if event.actor_id == row.user_id else str(event.actor_id)),
        }
        for event in row.events.order_by("created_at", "pk")[:200]
    ]
    return {"request": admin_request(row), "events": events}


def selfie_link(actor, request_id):
    """A short link to the member's photo. Every issue is recorded."""
    row = _get(request_id)
    if not _photo_on_file(row) or row.state == State.WITHDRAWN:
        raise WrappedError("selfie_unavailable", "The photo has been deleted.", 404)
    expiry = timezone.now() + SELFIE_LINK
    if row.selfie_expires_at is not None:
        expiry = min(expiry, row.selfie_expires_at)
    url = store.sign(row.selfie, expiry)
    _event(row, "photo_viewed", actor=actor)
    logger.info("Wrapped %s: photo link issued to admin account %s", row.pk, actor.pk)
    return {
        "url": url, "expires_at": expiry, "content_type": row.selfie.get("content_type"),
        "size_bytes": row.selfie.get("size_bytes"), "delete_by": row.selfie_expires_at,
    }


def _declared(body, name, content_type, max_bytes):
    item = body.get(name) if isinstance(body, dict) else None
    if not isinstance(item, dict):
        raise _invalid(f"Declare the {name}'s size and type.")
    size = item.get("size_bytes")
    if type(size) is not int or not 0 < size <= max_bytes:
        raise _invalid(f"The {name} must be between 1 byte and {max_bytes // MIB} MiB.")
    if item.get("content_type") != content_type:
        raise _invalid(f"The {name} must be {content_type}.")
    out = {"size_bytes": size, "content_type": content_type}
    for side in ("width", "height"):
        value = item.get(side)
        if value is not None:
            if type(value) is not int or not 0 < value <= MAX_SIDE:
                raise _invalid(f"The {name}'s {side} isn't valid.")
            out[side] = value
    return out


def begin_upload(actor, request_id, body):
    """Declare a finished video and poster; returns one signed PUT for each."""
    video = _declared(body, "video", VIDEO_TYPE, MAX_VIDEO_BYTES)
    poster = _declared(body, "poster", POSTER_TYPE, MAX_POSTER_BYTES)
    token = secrets.token_hex(8)
    expiry = timezone.now() + UPLOAD_LINK
    with transaction.atomic():
        row = _get(request_id, lock=True)
        if row.state == State.WITHDRAWN:
            raise _wrong_state(row.state)
        _not_media_intel(row)
        folder = store.show_prefix(row.pk, token)
        _schedule(folder, ORPHAN_DELAY)
        video["key"], poster["key"] = folder + "video.mp4", folder + "poster.jpg"
        row.upload = {"token": token, "video": video, "poster": poster}
        row.save(update_fields=("upload", "updated_at"))
        _event(row, "upload_started", actor=actor)
    grants = {
        name: store.upload_grant(item["key"], size_bytes=item["size_bytes"], content_type=item["content_type"], expiry=expiry)
        for name, item in (("video", video), ("poster", poster))
    }
    return {"upload": token, **grants}


def _stored(item, starts_with, offset=0):
    """A verified reference to one declared object, or None when it is missing or wrong."""
    found = store.info(item["key"])
    if found is None:
        return None
    generation, size, content_type = found
    if size != item["size_bytes"] or content_type != item["content_type"]:
        return None
    ref = {**item, "generation": generation}
    head = store.head(ref, offset + len(starts_with))
    return ref if head[offset:offset + len(starts_with)] == starts_with else None


def complete_upload(actor, request_id, token):
    """Check both uploaded files, make the request ready and delete the member's photo."""
    row = _get(request_id)
    pending = row.upload or {}
    if not isinstance(token, str) or not token or pending.get("token") != token:
        raise WrappedError("upload_incomplete", "That upload isn't the current one. Start it again.", 409)
    video = _stored(pending["video"], b"ftyp", offset=4)
    poster = _stored(pending["poster"], b"\xff\xd8\xff")
    if video is None or poster is None:
        raise WrappedError(
            "upload_incomplete", "The video or poster is missing or doesn't match what was declared.", 409,
        )
    selfie_folder = None
    with transaction.atomic():
        row = _get(request_id, lock=True)
        if row.state == State.WITHDRAWN:
            raise _wrong_state(row.state)
        _not_media_intel(row)
        if (row.upload or {}).get("token") != token:
            raise WrappedError("upload_incomplete", "That upload isn't the current one. Start it again.", 409)
        if row.video:
            # Links already issued for the replaced file stay valid until they expire.
            _schedule(_folder(row.video), REPLACED_DELAY)
        if row.selfie:
            selfie_folder = _folder(row.selfie)
            _schedule(selfie_folder)
            _event(row, "photo_deleted", reason="video_ready")
        row.video, row.poster, row.upload = video, poster, None
        row.selfie = row.selfie_expires_at = None
        row.state = State.READY
        row.ready_at = timezone.now()
        row.failure_code = row.failure_message = ""
        row.save()
        WrappedCleanup.objects.filter(prefix=_folder(video)).delete()
        _event(row, "video_ready", actor=actor, size_bytes=video["size_bytes"])
    logger.info("Wrapped %s: admin account %s uploaded the video", row.pk, actor.pk)
    if selfie_folder:
        purge(selfie_folder)
    return _get(request_id)


def _not_media_intel(row):
    """Operators leave a live media-intel show alone; ``failed`` (which withdraws it) is the exception."""
    if row.maker == MEDIA_INTEL and row.show_id is not None:
        raise WrappedError(
            "made_by_media_intel", "media-intel is making this one. Mark it failed to stop it.", 409, state=row.state,
        )


def set_state(actor, request_id, *, state, code="", message=""):
    """An operator's manual step: making, back to the queue, another photo, a look, or failed."""
    if not isinstance(state, str) or state not in OPERATOR_STATES:
        raise _invalid("Choose making, queued, needs_photo, needs_attention or failed.")
    if not isinstance(code, str) or not isinstance(message, str) or len(code) > 64 or len(message) > 300:
        raise _invalid("The code or message is too long.")
    purge_now = []
    with transaction.atomic():
        row = _get(request_id, lock=True)
        # A ready video can only be taken down, which is what "failed" does to it.
        if row.state == State.WITHDRAWN or (row.state == State.READY and state != State.FAILED):
            raise _wrong_state(row.state)
        if state != State.FAILED:
            _not_media_intel(row)
        previous = row.state
        if state == State.FAILED:
            ended = maker._end_show(row, "operator")
            if ended:
                purge_now.append(ended)
        row.sync_after = None
        # Neither state can continue with the photo on file, so it goes now.
        if state in (State.NEEDS_PHOTO, State.FAILED) and row.selfie:
            purge_now.append(_folder(row.selfie))
            row.selfie = row.selfie_expires_at = None
            _event(row, "photo_deleted", actor=actor, reason=state)
        if state == State.FAILED and (row.video or row.poster):
            purge_now.append(_folder(row.video or row.poster))
            row.video = row.poster = row.share_code = row.shared_at = row.ready_at = None
        for folder in purge_now:
            if not folder.startswith(SHOW_CLEANUP):
                _schedule(folder)
        row.state = state
        row.failure_code = code.strip() or OPERATOR_STATES[state]
        row.failure_message = message.strip() if row.failure_code else ""
        row.save()
        _event(row, "state_set", actor=actor, state=state, previous=previous, code=row.failure_code)
    logger.info("Wrapped %s: admin account %s set %s", row.pk, actor.pk, state)
    for folder in purge_now:
        purge(folder)
    return _get(request_id)


# ------------------------------------------------------------- public share

def shared(code):
    """The request behind a public link, or None unless it is ready and shared."""
    if not code:
        return None
    row = WrappedRequest.objects.filter(share_code=code, state=State.READY).first()
    return row if row is not None and row.video and row.poster else None


def count(row, field):
    WrappedRequest.objects.filter(pk=row.pk).update(**{field: F(field) + 1})


def video_link(row):
    return store.sign(row.video, timezone.now() + MEDIA_LINK)


def poster_bytes(row):
    return store.read(row.poster, MAX_POSTER_BYTES)


def report(row):
    """Count a viewer's report and alert the admins, at most once an hour per video."""
    now = timezone.now()
    count(row, "reports")
    due = WrappedRequest.objects.filter(pk=row.pk).filter(
        Q(report_alerted_at__isnull=True) | Q(report_alerted_at__lte=now - REPORT_ALERT_GAP),
    ).update(report_alerted_at=now)
    if due:
        WrappedRequest.objects.filter(pk=row.pk).update(alert_due="report")
        _event(row, "reported")
        deliver_alert(row.pk)


# ------------------------------------------------------------------ alerts

def _slack_text(value):
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _alert_text(row, kind):
    name = _slack_text(row.display_name or "A member")
    if kind == "report":
        return (f":warning: Someone reported {name}'s shared MLAI Wrapped {row.year}. "
                f"Reports so far: {row.reports}. Request `{row.pk}`.")
    if kind == "attention":
        why = {
            "weak_match": "their photo only possibly matches. Check the candidates in People, then let it go on or "
                          "withdraw it in media-intel's Wrapped → Automatic shows",
            "claimed": "someone they say they are is already in another member's show. Check it in media-intel's "
                       "Wrapped → Automatic shows",
            "could_not_start": "media-intel refused to start it. The request's events in the Wrapped admin have "
                               "the reason; mark it needs_photo to let them try again once it is fixed",
        }.get(row.failure_code, "it needs a look in media-intel's Wrapped → Automatic shows")
        return f":mag: {name}'s MLAI Wrapped {row.year} is waiting for an admin: {why}. Request `{row.pk}`."
    head = (f":clapper: New MLAI Wrapped {row.year} request from {name}." if kind == "new"
            else f":camera: {name} sent another photo for their MLAI Wrapped {row.year}.")
    character = "yes" if row.character else "no (use the stock character)"
    deadline = f" The photo is deleted at {row.selfie_expires_at:%H:%M UTC on %d %b}." if row.selfie_expires_at else ""
    return f"{head} Pixel character: {character}.{deadline} Request `{row.pk}`."


def deliver_alert(request_id):
    """Send the owed admin alert once. A failure, or no channel, leaves it owed for the worker."""
    row = WrappedRequest.objects.filter(pk=request_id).exclude(alert_due="").first()
    if row is None:
        return False
    kind = row.alert_due
    channel = str(getattr(settings, "COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL", "") or "").strip()
    if not channel:
        logger.warning("Wrapped %s: no alert channel is configured, so the %s alert stays owed", row.pk, kind)
        return False
    try:
        from mlai.staging_integrations import require_staging_capability
        require_staging_capability("slack")
        from integrations.services.slack import SlackService
        sent, _ = SlackService.send_message(channel, _alert_text(row, kind))
    except Exception:
        logger.exception("Wrapped %s: the %s alert failed", row.pk, kind)
        return False
    if sent:
        WrappedRequest.objects.filter(pk=row.pk, alert_due=kind).update(alert_due="")
    return bool(sent)


# ------------------------------------------------------------------ worker

def refresh_snapshot(request_id):
    """Take the stats and badge snapshot once. Returns whether it is now stored."""
    row = WrappedRequest.objects.select_related("user").filter(pk=request_id, snapshot_at__isnull=True).first()
    if row is None or row.state == State.WITHDRAWN:
        return False
    try:
        now = timezone.now()
        stats, badges = member_snapshot(row.user, row.year, now)
    except Exception:
        logger.exception("Wrapped %s: the stats snapshot failed", request_id)
        return False
    return bool(WrappedRequest.objects.filter(pk=request_id, snapshot_at__isnull=True).exclude(
        state=State.WITHDRAWN,
    ).update(stats=stats, badges=badges, snapshot_at=now))


def purge(prefix):
    """Empty a scheduled prefix, or withdraw a scheduled media-intel show, now. Returns False when it must be retried."""
    try:
        if prefix.startswith(SHOW_CLEANUP):
            maker.withdraw_show(prefix[len(SHOW_CLEANUP):])
        else:
            store.delete_prefix(prefix)
            if store.has_objects(prefix):
                raise OSError("Object removal pending")
    except Exception:
        logger.warning("Wrapped storage cleanup of %s will be retried", prefix, exc_info=True)
        WrappedCleanup.objects.filter(prefix=prefix).update(due=timezone.now() + timedelta(minutes=5))
        return False
    WrappedCleanup.objects.filter(prefix=prefix, due__lte=timezone.now()).delete()
    return True


def expire_photos(limit=50):
    """Delete photos past their deadline; a request that still needed one asks again."""
    expired = 0
    due = WrappedRequest.objects.filter(
        selfie__isnull=False, selfie_expires_at__lte=timezone.now(),
    ).values_list("pk", flat=True)[:limit]
    for pk in list(due):
        with transaction.atomic():
            row = WrappedRequest.objects.select_for_update().filter(pk=pk).first()
            if row is None or not row.selfie or row.selfie_expires_at > timezone.now():
                continue
            folder = _folder(row.selfie)
            _schedule(folder)
            row.selfie = row.selfie_expires_at = None
            if row.state in NEEDS_THE_PHOTO:
                row.state = State.NEEDS_PHOTO
                row.failure_code, row.failure_message = "photo_expired", ""
                # media-intel may have taken the photo for its show without our hearing back: read the show
                # again, whatever happened to our copy.
                row.sync_after = timezone.now() if maker.is_media_intel(row) and row.show_id else None
            row.save()
            _event(row, "photo_deleted", reason="deadline")
        purge(folder)
        expired += 1
    return expired


def clean_objects(limit=20):
    cleaned = 0
    for prefix in list(WrappedCleanup.objects.filter(due__lte=timezone.now()).order_by("due").values_list(
        "prefix", flat=True,
    )[:limit]):
        cleaned += purge(prefix)
    return cleaned


def tick():
    """One worker pass. Each part is bounded, so a backlog never blocks the others."""
    owed = list(WrappedRequest.objects.exclude(alert_due="").order_by("updated_at").values_list("pk", flat=True)[:20])
    missing = list(WrappedRequest.objects.filter(snapshot_at__isnull=True).exclude(
        state=State.WITHDRAWN,
    ).order_by("created_at").values_list("pk", flat=True)[:5])
    return {
        "alerts": sum(deliver_alert(pk) for pk in owed),
        "snapshots": sum(refresh_snapshot(pk) for pk in missing),
        "photos_expired": expire_photos(),
        **maker.tick(),
        "prefixes_cleaned": clean_objects(),
    }


def worker_status():
    now = timezone.now()
    return {
        "states": dict(WrappedRequest.objects.values("state").annotate(total=Count("pk")).values_list("state", "total")),
        "alerts_owed": WrappedRequest.objects.exclude(alert_due="").count(),
        "snapshots_missing": WrappedRequest.objects.filter(snapshot_at__isnull=True).exclude(
            state=State.WITHDRAWN).count(),
        "holding_media": WrappedRequest.objects.filter(
            Q(selfie__isnull=False) | Q(video__isnull=False) | Q(poster__isnull=False)).count(),
        "photos_past_deadline": WrappedRequest.objects.filter(selfie__isnull=False, selfie_expires_at__lte=now).count(),
        "cleanup_due": WrappedCleanup.objects.filter(due__lte=now).count(),
        "cleanup_pending": WrappedCleanup.objects.count(),
        **maker.worker_status(),
    }
