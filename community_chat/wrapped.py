"""MLAI Wrapped self-serve: who may opt in, consent, the request's life and its media.

New videos require a live, verified camera check.
Historical operator requests keep their administrative controls. The contract
for clients is ``docs/community-chat-wrapped.md``.

Storage I/O stays outside database transactions. Before an object is written,
its prefix is recorded in ``WrappedCleanup``; the record is removed only when a
request row owns the object, so a crash in between never strands a photo.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from . import wrapped_media_intel as maker
from . import wrapped_people as people
from . import wrapped_storage as store
from .onboarding_models import CommunityMemberConsent
from .wrapped_models import (
    AUTOMATIC_MAKERS, MEDIA_INTEL, PEOPLE, SHOW_CLEANUP, WRAPPED_DELETE, WrappedCleanup, WrappedEvent, WrappedRequest,
)
from .wrapped_snapshot import display_name, member_snapshot, stat_cards

logger = logging.getLogger(__name__)
State = WrappedRequest.State

# The live burst requires fresh consent. Review the changed wording before rollout.
CONSENT_VERSION = "wrapped-au-3"
# The temporary photo upload (``wrapped_upload``) has its own notice and version.
UPLOAD_CONSENT_VERSION = "wrapped-au-upload-2"
# Earlier wording only covered photos from events the member checked into. Those requests keep that filter.
CHECK_IN_VERSIONS = ("wrapped-au-1", "wrapped-au-2", "wrapped-au-upload-1")
# A request an operator linked to the member's tagged person (``operator_link``): no photo of theirs is used,
# so it rests on no photo-match consent.
OPERATOR_LINK_VERSION = "wrapped-operator-link-1"
# The versions that authorise automatic selection and a new render.
AUTOMATIC_VERSIONS = (CONSENT_VERSION, UPLOAD_CONSENT_VERSION, "wrapped-au-2", "wrapped-au-upload-1",
                      OPERATOR_LINK_VERSION)
# Older opt-ins never authorise automatic selection. Already queued videos may finish.
CAMERA_VERSIONS = (*AUTOMATIC_VERSIONS, "wrapped-au-1")
PHOTO_MATCH = "wrapped_photo_match"
PIXEL_CHARACTER = "wrapped_pixel_character"
CONSENT = {
    "version": CONSENT_VERSION,
    "title": "Make my Wrapped",
    "items": [{
        "key": "photo_match", "required": True,
        "text": "Use my camera shots to find me in photos from MLAI events "
                "and automatically make my private video.",
    }],
    "notice": "The camera check helps us see you’re a real person. We send one shot to our photo "
              "matching service. It must confirm it discarded the shot and face measurements. "
              "We don’t save camera shots or a face profile in the MLAI database. Your video is private "
              "by default. You can delete your Wrapped. Original photos, audit records and shared copies remain.",
}
UPLOAD_CONSENT = {
    "version": UPLOAD_CONSENT_VERSION,
    "title": "Make my Wrapped",
    "items": [{
        "key": "photo_match", "required": True,
        "text": "Use the selfie I upload to find me in photos from MLAI events "
                "and automatically make my private video.",
    }],
    "notice": "We send your selfie to our photo matching service, which must confirm it discarded the photo "
              "and face measurements. We don’t save your selfie or a face profile in the MLAI database. "
              "Your video is private by default. You can delete your Wrapped. Original photos, audit records "
              "and shared copies remain.",
}

MIB = 1024 * 1024
MAX_PHOTO_BYTES = 8 * MIB
CLIENT_PHOTO_SIDE = 2048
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
# Signs a member's links to a video or poster media-intel keeps (``media_url``).
MEDIA_SALT = "community_chat.wrapped.media"

# Seconds a client waits before asking again, per working state.
POLL = {State.MATCHING: 5, State.MAKING: 5, State.QUEUED: 30, State.NEEDS_ATTENTION: 30}
LABELS = {
    State.MATCHING: "Finding you in event photos…",
    State.NEEDS_PHOTO: "Please repeat the camera check.",
    State.CONFIRM: "Delete this older request to start again.",
    State.QUEUED: "Your Wrapped is on its way.",
    State.MAKING: "Making your video…",
    State.READY: "Your Wrapped is ready.",
    State.NEEDS_ATTENTION: "The MLAI team is taking a look.",
    State.FAILED: "We couldn't make your Wrapped.",
}
FAILURE_MESSAGES = {
    # Why a media-intel show waits for an admin (``wrapped_media_intel``).
    "weak_match": "We couldn’t get a clear match. Try again in better light.",
    "claimed": "Someone else's Wrapped already uses these photos, so the MLAI team is taking a look.",
    "could_not_start": "We couldn't start your Wrapped, so the MLAI team is taking a look.",
    "photo_unusable": "We couldn't use that photo. Repeat the camera check with only your face in view.",
    "photo_expired": "Your upload expired before we could make your video. You can delete this request below.",
    "not_found_in_photos": "We couldn't find you in this year's event photos.",
    "could_not_make": "We couldn't make your Wrapped. You can try again.",
    # No tagged person in media-intel has the member's name, or more than one does (``wrapped_people``).
    "not_tagged": "We're finding you in this year's event photos. The MLAI team will finish your Wrapped.",
    "name_ambiguous": "We're finding you in this year's event photos. The MLAI team will finish your Wrapped.",
}
# What to ask for instead while only the temporary photo upload is open (``wrapped_upload``).
UPLOAD_LABELS = {State.NEEDS_PHOTO: "Please send another photo of you."}
UPLOAD_FAILURE_MESSAGES = {
    "weak_match": "We couldn’t get a clear match. Try a clearer photo of just your face.",
    "photo_unusable": "We couldn't use that photo. Send a clear photo with only your face in view.",
}
# States the member may send a photo from, besides having no live request. A media-intel show waiting
# on an owner for a weak match also takes a clearer photo (``_takes_a_photo``).
RESTARTABLE = {State.FAILED, State.NEEDS_PHOTO}
# States an operator may set, and the failure code each defaults to.
OPERATOR_STATES = {
    State.QUEUED: "", State.MAKING: "", State.NEEDS_ATTENTION: "",
    State.NEEDS_PHOTO: "photo_unusable", State.FAILED: "could_not_make",
}
# States a request leaves by itself, with no photo, when a status read finds the member's tagged person
# (``autostart``): one the retired show route left, or a people-route one still waiting for a person or a photo.
AUTOSTART_FROM = {State.FAILED, State.NEEDS_ATTENTION, State.NEEDS_PHOTO}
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


def _stored_folder(ref):
    """The cleanup prefix of a file this backend stored, or None for none or one media-intel keeps."""
    return _folder(ref) if isinstance(ref, dict) and ref.get("key") else None


def share_base():
    base = getattr(settings, "COMMUNITY_CHAT_WRAPPED_SHARE_BASE_URL", "") or getattr(
        settings, "COMMUNITY_CHAT_FRONTEND_URL", "") or "https://chat.mlai.au"
    return str(base).rstrip("/")


def share_url(code):
    return f"{share_base()}/wrapped/{code}"


def caption(for_year):
    """Suggested text only. Never include a personal detail or a signed media link."""
    return f"The people who made my year at MLAI 💛 Here’s my {for_year} in photos. #MLAIWrapped"


def _record_consent(user, purpose, granted, source, version=CONSENT_VERSION):
    """Append evidence when the choice or the wording changed since the last record."""
    previous = CommunityMemberConsent.objects.filter(user_id=user.pk, purpose=purpose).order_by("-pk").first()
    if previous and previous.granted == granted and previous.policy_version == version:
        return
    if previous is None and not granted:
        # Nothing was ever given, so there is nothing to refuse or withdraw.
        return
    CommunityMemberConsent.objects.create(
        user_id=user.pk, purpose=purpose, granted=granted, policy_version=version, source=source[:64],
    )


# ------------------------------------------------------------ member status

def _failure(row, upload_only=False):
    if row is None or row.state not in (State.NEEDS_PHOTO, State.NEEDS_ATTENTION, State.FAILED) or not row.failure_code:
        return None
    message = row.failure_message or FAILURE_MESSAGES.get(row.failure_code, "")
    if upload_only:
        camera_wording = {
            **{maker.PHOTO_PROBLEMS[reason]: text for reason, text in maker.UPLOAD_PHOTO_PROBLEMS.items()},
            **{FAILURE_MESSAGES[code]: text for code, text in UPLOAD_FAILURE_MESSAGES.items()},
        }
        message = camera_wording.get(message, message)
    return {"code": row.failure_code, "message": message}


def _video(row):
    if row.state != State.READY or not row.video or not row.poster:
        return None
    expiry = timezone.now() + MEDIA_LINK
    filename = f"mlai-wrapped-{row.year}.mp4"
    if maker.in_media_intel(row.video):
        if not row.show_id:
            return None
        # media-intel keeps the files; each link leads to a fresh one of its own when followed.
        video = media_url(row, "video")
        links = {"url": video, "download_url": video, "poster_url": media_url(row, "poster")}
    else:
        links = {
            "url": store.sign(row.video, expiry),
            "download_url": store.sign(row.video, expiry, download_as=filename),
            "poster_url": store.sign(row.poster, expiry),
        }
    return {
        **links,
        "content_type": row.video.get("content_type", VIDEO_TYPE),
        "size_bytes": row.video.get("size_bytes"),
        "filename": filename,
        "expires_at": expiry,
    }


def status(user, row=None, *, load=True):
    """The one object every member endpoint answers with. Reading it may start the member's Wrapped (``autostart``)."""
    if row is None and load:
        row = autostart(user, reachable(user))
    state = row.state if row is not None else "none"
    live = row is not None and state != State.WITHDRAWN
    from . import wrapped_capture, wrapped_upload
    can_start = available(user, row)
    takes_photo = can_start and (
        not live or (row.year == year() and _takes_a_photo(row) and row.maker in AUTOMATIC_MAKERS
                     and row.consent_version in AUTOMATIC_VERSIONS and not row.selfie
                     and (row.state == State.FAILED or row.attempts < MAX_ATTEMPTS))
    )
    can_capture = takes_photo and wrapped_capture.eligible(user)
    # The temporary upload path (no camera check) is gated on its own switch.
    can_upload = takes_photo and wrapped_upload.eligible(user)
    upload_only = wrapped_upload.enabled()
    shown, label = maker.member_view(row if live else None)
    if live and people.is_people(row):
        label = people.member_view(row)
    # Old clients understand needs_attention and keep the delete action. Leave
    # the operator queue and alert untouched so recovery stays possible.
    if (state == State.QUEUED and not row.maker and row.alert_due == "new"
            and not str(getattr(settings, "COMMUNITY_CHAT_WRAPPED_ALERT_CHANNEL", "") or "").strip()):
        state = State.NEEDS_ATTENTION
        label = "Your earlier upload is waiting for manual review. Your video hasn’t started. You can delete it below."
    if state == State.NEEDS_PHOTO and row.failure_code == "photo_expired" and not (can_capture or can_upload):
        state = State.NEEDS_ATTENTION
        label = FAILURE_MESSAGES["photo_expired"]
    if upload_only and not label:
        label = UPLOAD_LABELS.get(state, "")
    return {
        # Clients with an upload picker use available as their only launch gate.
        "available": can_start and (live or can_capture or can_upload),
        "seasonal": bool(can_start and (
            can_capture or can_upload
            or (live and row.year == year() and row.consent_version in AUTOMATIC_VERSIONS
                and state in (*POLL, State.READY) and (wrapped_capture.enabled() or wrapped_upload.enabled()))
        )),
        "year": row.year if live else year(),
        "state": state,
        "working": state in POLL,
        "poll_after_seconds": POLL.get(state),
        "progress_label": label or LABELS.get(state, ""),
        "name": row.display_name if live else "",
        "character": bool(live and row.character),
        "consent": UPLOAD_CONSENT if upload_only else CONSENT,
        "photo": {
            "live_capture": can_capture,
            "upload": can_upload,
            "content_types": list(wrapped_upload.CONTENT_TYPES.values()) if can_upload else [],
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
            "caption": caption(row.year if live else year()),
        },
        "failure": _failure(row, upload_only),
        "requested_at": row.created_at if row is not None else None,
        "updated_at": row.updated_at if row is not None else None,
    }


# --------------------------------------------------------- the tagged person

def standing_consent(user, row):
    """The consent version a request made with no new tick would rest on, or None when the member must give it.

    Their own request's version while it lasts, else the version of their last photo-match consent while it
    stands. A withdrawal records the consent's end, so a member who deleted their Wrapped is never started again.
    Only versions that authorise an automatic video count.
    """
    latest = CommunityMemberConsent.objects.filter(user_id=user.pk, purpose=PHOTO_MATCH).order_by("-pk").first()
    if latest is None or not latest.granted:
        return None
    version = row.consent_version if row is not None and row.state != State.WITHDRAWN else latest.policy_version
    return version if version in AUTOMATIC_VERSIONS else None


def _start_consent(user, row):
    """What a status read's start rests on: the member's standing consent, else an operator's link of this
    request to their tagged person (no photo of theirs is used), else None."""
    version = standing_consent(user, row)
    if version is None and people.operator_linked(row):
        return OPERATOR_LINK_VERSION
    return version


def _autostarts(user, row):
    """Whether a status read may make this member's Wrapped from their tagged person, before their consent is read."""
    if not maker.enabled() or not available(user, row):
        return False
    if row is None or row.state == State.WITHDRAWN:
        return True
    if (row.year != year() or row.state not in AUTOSTART_FROM or row.maker not in AUTOMATIC_MAKERS
            or row.selfie or not maker.same_destination(row)):
        return False
    # A people-route video that failed, say on a download host not yet allowed, is made again by a read only
    # now and then and a few times (``wrapped_people.read_may_retry``); after that, another photo or an operator.
    if people.is_people(row) and row.state == State.FAILED:
        return people.read_may_retry(row, timezone.now())
    return True


def autostart(user, row):
    """For ``status``: start the member's Wrapped from their tagged person, with no photo and no new tick.

    Only when their name points at exactly one tagged person and their consent stands (``standing_consent``),
    or an operator linked this request to their person (``operator_link``), which needs no consent. The request is created, or a failed or waiting one, also one the retired show
    route left, is restarted on the people route; its show, if any, is withdrawn. Anyone else keeps the photo
    path, untouched. People is read from a short-lived copy (``wrapped_people.directory_for_a_read``), and the
    first step runs once here like a photo start's, so a read asks media-intel for at most one heavy call.
    Returns the request to show.
    """
    if not _autostarts(user, row):
        return row
    version = _start_consent(user, row)
    if version is None:
        return row
    live = row is not None and row.state != State.WITHDRAWN
    try:
        directory = people.directory_for_a_read()
        link = people.link_for(user, row if live else None, directory) if directory is not None else None
    except maker.mi.ShowError:
        logger.warning("Wrapped: media-intel's People could not be read for account %s's status", user.pk)
        return row
    if link is None or link["match"] != "matched":
        return row
    ended = None
    with transaction.atomic():
        _lock_user(user)
        locked = current(user, lock=True)
        if (getattr(locked, "pk", None), getattr(locked, "state", None)) != (getattr(row, "pk", None),
                                                                           getattr(row, "state", None)):
            # The member, an operator or the worker moved it meanwhile; show what it is now.
            return reachable(user)
        if not _autostarts(user, locked) or _start_consent(user, locked) != version:
            return locked
        previous = locked.state if live else None
        retry = people.read_retries(locked) + 1 if live and people.is_people(locked) and previous == State.FAILED else 0
        if not live:
            locked = WrappedRequest(user_id=user.pk, year=year())
        else:
            ended = maker._end_show(locked, "replaced")
        now = timezone.now()
        if not locked.snapshot_at or locked.state == State.FAILED:
            locked.stats, locked.badges = member_snapshot(user, year(), now)
            locked.snapshot_at = now
        locked.display_name, locked.consent_version = display_name(user), version
        locked.maker, locked.character, locked.alert_due = PEOPLE, False, ""
        people.opened(locked, link, now)
        if retry:
            locked.show.update(read_retries=retry, read_retried_at=now.isoformat())
        locked.save()
        _event(locked, "auto_started", previous=previous, consent_version=version, route=people.ROUTE,
               match=link["match"], linked_by=link.get("linked_by", ""), **({"retry": retry} if retry else {}))
    logger.info("Wrapped %s: started from account %s's tagged person on a status read", locked.pk, user.pk)
    if ended:
        purge(ended)
    try:
        if people.advance(locked.pk):
            locked.refresh_from_db()
    except Exception:
        logger.exception("Wrapped %s: the first step of the people route failed; the worker retries", locked.pk)
    return locked


def operator_link(user, person_id):
    """For ``wrapped_link_emails``: make this member's Wrapped from ``person_id``, a named person in People.

    Creates this year's request, or relinks a live one, on the people route with the operator's link and starts
    it. No photo of theirs is used, so a new request rests on the link (``OPERATOR_LINK_VERSION``), not on a
    photo-match consent, and is shown when they open Wrapped. A member who deleted this year's Wrapped, or whose
    request an operator made by hand, is left alone. Returns ``linked``, ``already_linked``, ``withdrawn`` or
    ``kept_manual_request``.
    """
    ended = None
    with transaction.atomic():
        _lock_user(user)
        row = current(user, lock=True)
        if row is not None and row.state == State.WITHDRAWN:
            return "withdrawn"
        if row is not None and (row.maker not in AUTOMATIC_MAKERS or row.selfie):
            return "kept_manual_request"
        show = (row.show or {}) if row is not None else {}
        if (people.is_people(row) and show.get("person_id") == person_id
                and row.state in (State.QUEUED, State.MAKING, State.READY)):
            if show.get("linked_by") != "operator":
                row.show = {**show, "linked_by": "operator"}
                row.save(update_fields=["show", "updated_at"])
                _event(row, "person_linked", by="operator", via="email")
            return "already_linked"
        now = timezone.now()
        if row is None:
            row = WrappedRequest(user_id=user.pk, year=year(), consent_version=OPERATOR_LINK_VERSION)
        else:
            # Relinking (``people.opened``) deletes a Wrapped the earlier link made here.
            ended = maker._end_show(row, "replaced")
            if row.consent_version not in AUTOMATIC_VERSIONS:
                row.consent_version = OPERATOR_LINK_VERSION
            # A video of someone else, and any public link to it, goes.
            row.video = row.poster = row.ready_at = row.share_code = row.shared_at = None
        if not row.snapshot_at or row.state == State.FAILED:
            row.stats, row.badges = member_snapshot(user, year(), now)
            row.snapshot_at = now
        row.display_name = display_name(user)
        row.maker, row.character, row.alert_due = PEOPLE, False, ""
        people.opened(row, {"match": "matched", "person_id": person_id, "linked_by": "operator"}, now)
        row.save()
        _event(row, "person_linked", by="operator", via="email")
    if ended:
        purge(ended)
    try:
        people.advance(row.pk)
    except Exception:
        logger.exception("Wrapped %s: the first step of the people route failed; the worker retries", row.pk)
    return "linked"


# ------------------------------------------------------------------- photo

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


def start(user, *, capture, photo, consent_version, photo_match, client_id="", platform="", gate=None):
    """Match once in memory, then automatically start the private video.

    ``gate`` is the path the photo came through: the live camera check
    (``wrapped_capture``, the default) or the temporary upload
    (``wrapped_upload``). It decides who is eligible and rechecks ``capture``
    under the member lock; everything else is the same for both.
    """
    from . import wrapped_capture
    gate = gate or wrapped_capture
    if consent_version != getattr(gate, "CONSENT_VERSION", CONSENT_VERSION) or photo_match is not True:
        raise _invalid()
    if not maker.enabled() or not gate.eligible(user):
        raise _unavailable()
    previous = current(user)
    _check_startable(previous)
    gate.authorise_commit(user, previous, capture)
    if previous and not maker.same_destination(previous):
        raise _unavailable()
    # A withdrawal of an earlier show still to be done runs on its own: the people route starts no show.
    # The show-pack route (``wrapped_media_intel``) no longer starts: the video is the member's tagged
    # person's Wrapped cut (``wrapped_people``). The photo is sent, to the disposable Australian match only,
    # when no tagged person has the member's name; otherwise it is dropped here.
    sent = False
    try:
        link = people.link_for(user, previous)
        if link["match"] == "none":
            link, sent = people.find_by_photo(photo), True
    except maker.mi.ShowError:
        raise WrappedError("maker_unavailable", "We couldn't start your Wrapped. Try again later.", 503) from None
    finally:
        photo.close()

    # A cancellation or new grant while media-intel was asked wins.
    with transaction.atomic():
        _lock_user(user)
        row = current(user, lock=True)
        _check_startable(row)
        gate.authorise_commit(user, row, capture)
        if row is None or row.state == State.WITHDRAWN:
            row = WrappedRequest(user_id=user.pk, year=year())
        elif row.consent_version not in AUTOMATIC_VERSIONS or row.maker not in AUTOMATIC_MAKERS or row.selfie:
            raise WrappedError("restart_required", "Delete the earlier request or wait for cleanup, then start again.", 409)
        # A show the retired route left waiting is withdrawn: the request goes on from the tagged person.
        ended = maker._end_show(row, "replaced") if row.maker == MEDIA_INTEL else None
        now = timezone.now()
        if not row.snapshot_at or row.state == State.FAILED:
            row.stats, row.badges = member_snapshot(user, year(), now)
            row.snapshot_at = now
        row.attempts = 1 if row.state == State.FAILED else row.attempts + 1
        row.display_name, row.consent_version = display_name(user), consent_version
        row.maker, row.character, row.alert_due = PEOPLE, False, ""
        people.opened(row, link, now)
        if row.state == State.NEEDS_ATTENTION:
            row.alert_due = "attention"
        row.save()
        source = client_id or platform or "mlai_chat"
        _record_consent(user, PHOTO_MATCH, True, source, consent_version)
        _record_consent(user, PIXEL_CHARACTER, False, source, consent_version)
        _event(row, "started" if row.attempts == 1 else "photo_sent", actor=user, platform=platform,
               attempt=row.attempts, consent_version=consent_version, route=people.ROUTE,
               match=link["match"], linked_by=link.get("linked_by", ""), **getattr(gate, "EVENT_DETAIL", {}))
        _event(row, "disposal_acknowledged" if sent else "photo_not_used", attempt=row.attempts)
    if ended:
        purge(ended)
    if row.state == State.QUEUED:
        try:
            if people.advance(row.pk):
                row.refresh_from_db()
        except Exception:
            logger.exception("Wrapped %s: the first step of the people route failed; the worker retries", row.pk)
    if row.alert_due:
        deliver_alert(row.pk)
    return row


def share(user, *, public):
    if type(public) is not bool:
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
        from . import wrapped_capture
        wrapped_capture.revoke(user.pk)
        if row is None or row.state == State.WITHDRAWN:
            return row
        # A request media-intel made may hold nothing stored here: its show's withdrawal removes everything.
        path = store.stored_prefix(row)
        if path:
            _schedule(path)
        ended = maker._end_show(row, "withdrawn")
        people.forget(row, "withdrawn")
        row.show, row.show_id, row.sync_after = None, None, None
        row.state = State.WITHDRAWN
        row.withdrawn_at = timezone.now()
        row.selfie = row.selfie_expires_at = row.video = row.poster = row.upload = None
        row.stats, row.badges, row.snapshot_at = None, [], None
        row.share_code = row.shared_at = None
        row.display_name = row.failure_code = row.failure_message = row.alert_due = ""
        row.character = False
        row.save()
        source = client_id or platform or "mlai_chat"
        version = (UPLOAD_CONSENT_VERSION if row.consent_version in (UPLOAD_CONSENT_VERSION, "wrapped-au-upload-1")
                   else CONSENT_VERSION)
        _record_consent(user, PHOTO_MATCH, False, source, version)
        _record_consent(user, PIXEL_CHARACTER, False, source, version)
        _event(row, "withdrawn", actor=user, platform=platform, client_id=client_id)
    logger.info("Wrapped %s: account %s withdrew", row.pk, user.pk)
    if path:
        purge(path)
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
    if row.maker:  # Only the historical operator workflow permits a download.
        return False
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
        "maker": row.maker or "operator",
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


def _generated_members_by_year(for_year=None):
    """Count request owners who ever received a finished video, even after withdrawal."""
    events = WrappedEvent.objects.filter(kind="video_ready")
    if for_year is not None:
        events = events.filter(request__year=for_year)
    return dict(events.values("request__year").annotate(
        members=Count("request__user_id", distinct=True),
    ).values_list("request__year", "members"))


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
        "generated_members": _generated_members_by_year(for_year).get(for_year, 0),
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
    if row.maker and (not row.show_id or row.state == State.READY):
        raise WrappedError("automated_request", "This request can only be made automatically.", 409)
    if row.maker in AUTOMATIC_MAKERS and row.show_id is not None:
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
        retry_refused = (row.maker == MEDIA_INTEL and not row.show_id and row.failure_code == "could_not_start"
                         and state == State.NEEDS_PHOTO and not row.selfie)
        if state != State.FAILED and not retry_refused:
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
            stored = _stored_folder(row.video) or _stored_folder(row.poster)
            if stored:
                purge_now.append(stored)
            row.video = row.poster = row.share_code = row.shared_at = row.ready_at = None
        for folder in purge_now:
            if not folder.startswith(SHOW_CLEANUP):
                _schedule(folder)
        if state == State.FAILED and isinstance(row.show, dict):
            # A status read never makes an operator's failed video again (``wrapped_people.read_may_retry``).
            row.show = {**row.show, "operator_failed": True}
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
    """A link to the video, for now. Raises ``media_intel_shows.ShowError`` when media-intel can't give one."""
    if maker.in_media_intel(row.video):
        return maker.media_link(row, "video")
    return store.sign(row.video, timezone.now() + MEDIA_LINK)


def poster_bytes(row):
    return store.read(row.poster, MAX_POSTER_BYTES)


def _show_mark(show_id):
    """Binds a member's link to one show without showing media-intel's ID for it."""
    return salted_hmac(MEDIA_SALT, str(show_id), algorithm="sha256").hexdigest()[:32]


def media_url(row, kind):
    """A member's link to the ``video`` or ``poster`` media-intel keeps, valid for ``MEDIA_LINK``.

    It names the request and its show, never a media-intel link: following it asks media-intel for a fresh one.
    """
    token = signing.dumps([str(row.pk), _show_mark(row.show_id), kind], salt=MEDIA_SALT)
    name = "video.mp4" if kind == "video" else "poster.jpg"
    path = reverse("wrapped_member_media", kwargs={"token": token, "name": name})
    return settings.DEFAULT_BACKEND_URL.rstrip("/") + path


def linked(token, kind):
    """The ready request a member's ``media_url`` names, or None once it expired or the request moved on."""
    try:
        request_id, show, signed = signing.loads(token, salt=MEDIA_SALT, max_age=MEDIA_LINK)
        request_id = uuid.UUID(request_id)
    except (signing.BadSignature, TypeError, ValueError, AttributeError):
        return None
    if signed != kind:
        return None
    row = WrappedRequest.objects.filter(pk=request_id, show_id__isnull=False, state=State.READY).first()
    if row is None or not isinstance(show, str) or not constant_time_compare(show, _show_mark(row.show_id)):
        return None
    return row if maker.in_media_intel(getattr(row, kind)) else None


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
    if row.consent_version in CAMERA_VERSIONS and row.maker in AUTOMATIC_MAKERS:
        # New requests stay in the local operator queue. No personal data in Slack.
        WrappedRequest.objects.filter(pk=row.pk, alert_due=kind).update(alert_due="")
        return False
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


def _in_media_intel(prefix):
    return prefix.startswith((SHOW_CLEANUP, WRAPPED_DELETE))


def purge(prefix):
    """Empty a scheduled prefix, withdraw a scheduled media-intel show, or delete a scheduled people-route Wrapped
    in media-intel, now. Returns False when it must be retried."""
    try:
        if prefix.startswith(SHOW_CLEANUP):
            maker.withdraw_show(prefix[len(SHOW_CLEANUP):])
        elif prefix.startswith(WRAPPED_DELETE):
            people.delete_wrapped(prefix[len(WRAPPED_DELETE):])
        else:
            store.delete_prefix(prefix)
            if store.has_objects(prefix):
                raise OSError("Object removal pending")
    except people.StillInUse:
        # Another live request shows this Wrapped: it goes once that one does.
        WrappedCleanup.objects.filter(prefix=prefix).update(due=timezone.now() + people.IN_USE_RECHECK)
        return False
    except Exception:
        # A people-route deletion's record carries a name: only its Wrapped id is logged.
        shown = prefix[:len(WRAPPED_DELETE) + 36] if prefix.startswith(WRAPPED_DELETE) else prefix
        logger.warning("Wrapped cleanup of %s will be retried", shown, exc_info=True)
        WrappedCleanup.objects.filter(prefix=prefix).update(due=timezone.now() + timedelta(minutes=5))
        return False
    done = WrappedCleanup.objects.filter(prefix=prefix)
    if not _in_media_intel(prefix):
        # A storage prefix rescheduled for later meanwhile may get a new object first.
        done = done.filter(due__lte=timezone.now())
    # What media-intel confirmed withdrawn or deleted is gone for good: its record never runs again.
    done.delete()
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
        **people.tick(),
        "prefixes_cleaned": clean_objects(),
    }


def worker_status():
    now = timezone.now()
    return {
        "states": dict(WrappedRequest.objects.values("state").annotate(total=Count("pk")).values_list("state", "total")),
        "generated_members_by_year": {year(): 0, **_generated_members_by_year()},
        "alerts_owed": WrappedRequest.objects.exclude(alert_due="").count(),
        "snapshots_missing": WrappedRequest.objects.filter(snapshot_at__isnull=True).exclude(
            state=State.WITHDRAWN).count(),
        "holding_media": WrappedRequest.objects.filter(
            Q(selfie__isnull=False) | Q(video__isnull=False) | Q(poster__isnull=False)).count(),
        "photos_past_deadline": WrappedRequest.objects.filter(selfie__isnull=False, selfie_expires_at__lte=now).count(),
        "cleanup_due": WrappedCleanup.objects.filter(due__lte=now).count(),
        "cleanup_pending": WrappedCleanup.objects.count(),
        **maker.worker_status(),
        **people.worker_status(),
    }
