"""MLAI Wrapped made by a media-intel show: the earlier automatic maker, kept to follow and withdraw its shows.

New requests no longer start here: they are made from the member's tagged person
and their Wrapped cut (``wrapped_people``), because the show route needs a show
pack and approved folders the workspace doesn't have. ``begin`` is not called.

The matcher must confirm disposal of its input before returning a match
reference. Only that reference reaches the show. Never persist a capture for
a retry. If a start is lost, retire it by request id. Only a single strong
match and photos from the year's MLAI events (only checked-in events under
earlier wording) can reach the private video. A finished
show's video and poster stay in media-intel, in Australia, until the show is
withdrawn: the backend checks them once and keeps no copy. Members follow a
fresh media-intel link to them each time (``media_link``), never a stored one.

The show is told the member's display name, their stats and shareable badges,
the year and the request id (as ``external_ref``), never their account or
contact details. The character is always stock.

Calls to media-intel run while the request row is locked, so the member, the
worker and an operator never act on one show at once. Reading the finished
files runs outside any transaction.
"""

from __future__ import annotations

import io
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from . import media_intel_shows as mi
from . import wrapped as core
from . import wrapped_attendance as access
from .wrapped_models import (
    MEDIA_INTEL, PEOPLE, SHOW_CLEANUP, SHOW_REF, UNCONFIRMED_START, WrappedCleanup, WrappedRequest, show_withdrawal,
    shows_cleanup,
)
from .wrapped_stats import COLUMNS, FALLBACK_NAME

logger = logging.getLogger(__name__)
State = WrappedRequest.State

# media-intel's show state -> the request's state. A ready show stays "making" until its files are checked.
MI_STATE = {
    "needs_photo": State.NEEDS_PHOTO,
    "needs_admin": State.NEEDS_ATTENTION,
    "queued": State.QUEUED,
    "making": State.MAKING,
    "ready": State.MAKING,
    "failed": State.FAILED,
}
# How long the worker waits before reading a show again, by the request's state.
READ_EVERY = {
    State.NEEDS_ATTENTION: timedelta(minutes=2),
    State.QUEUED: timedelta(minutes=1),
    State.MAKING: timedelta(seconds=30),
}
RETRY = timedelta(minutes=2)
# Held while the finished files are checked, so a second worker pass does not check them again.
DELIVERY_LEASE = timedelta(minutes=15)
PER_TICK = 10
# How long one fresh media-intel file link is handed out again. Its 60 seconds leave a visitor the rest.
LINK_REUSE = 20
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Stats that travel as the level-up scene rather than as stat slides, with media-intel's length limits.
LEVEL_UP = {"Level": ("level", 12), "Rank": ("rank", 40)}

PHOTO_PROBLEMS = {
    "no_face": "We couldn't see a face in that photo. Repeat the camera check in even light.",
    "several_faces": "That photo has more than one person in it. Repeat the camera check with just you in view.",
    "face_too_small": "Your face is too small in that photo. Move closer to the camera and try again.",
    "face_blurred": "That photo is a little blurry. Hold still while facing the camera and try again.",
    "face_turned_away": "Face the camera directly when you return to the centre.",
    "no_match": "We couldn't find you in this year's event photos. Try the camera check again.",
}
# The same problems while only the temporary photo upload is open (``wrapped.status``).
UPLOAD_PHOTO_PROBLEMS = {
    "no_face": "We couldn't see a face in that photo. Send a clear photo of your face in even light.",
    "several_faces": "That photo has more than one person in it. Send a photo with just you in it.",
    "face_too_small": "Your face is too small in that photo. Send a closer photo of your face.",
    "face_blurred": "That photo is a little blurry. Send a sharper photo of your face.",
    "face_turned_away": "Send a photo where you're facing the camera directly.",
    "no_match": "We couldn't find you in this year's event photos. Try another photo of you.",
}
# Why a show waits for an admin; the member's words are ``wrapped.FAILURE_MESSAGES``.
ATTENTION = ("weak_match", "claimed", "could_not_start")
REASON_CODES = frozenset((*PHOTO_PROBLEMS, *ATTENTION, "no_photos", "render_failed"))
NO_PHOTOS = "None of your event photos can be used for a video right now."
STAGES = {
    "character": "Preparing your video…",
    "rendering": "Making your video…",
    "storing": "Almost done…",
}


def enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED", False))


def same_destination(row):
    """Never follow or discard a pending job in a different workspace."""
    expected = (row.show or {}).get("destination")
    return not expected or expected == mi.destination()


def is_media_intel(row):
    return row is not None and row.maker == MEDIA_INTEL


def _id(value):
    return value if isinstance(value, str) and UUID.fullmatch(value) else None


def _text(value, limit):
    return " ".join(str(value or "").split())[:limit]


def _count(value):
    return value if type(value) is int and value >= 0 else None


# ------------------------------------------------------------- the show's answer

def view_slice(view):
    """Keep only progress metadata. Never save a gallery, face IDs or provider URLs."""
    state = view.get("state")
    reason = view.get("reason")
    out = {"state": state, "reason": reason if isinstance(reason, str) and reason in REASON_CODES else ""}
    if state == "needs_photo":
        out["photos_left"] = _count(view.get("photos_left"))
    if state in ("queued", "making") and isinstance(view.get("queue"), dict):
        queue = view["queue"]
        out["queue"] = {
            "position": _count(queue.get("position")),
            "ahead": _count(queue.get("ahead")),
            "estimated_start_seconds": _count(queue.get("estimated_start_secs")),
            "estimated_ready_seconds": _count(queue.get("estimated_ready_secs")),
        }
    if state == "making" and isinstance(view.get("stage"), str) and view["stage"] in STAGES:
        out["stage"] = view["stage"]
    return out


def _apply(row, view, now):
    """Set the request from the show's answer. Returns media-intel's state, or None for a state it does not
    know or an answer it cannot read (the request is left as it was and read again later). The caller saves."""
    mi_state = view.get("state")
    if not isinstance(mi_state, str) or mi_state not in MI_STATE:
        logger.warning("Wrapped %s: media-intel returned an unknown show state", row.pk)
        row.sync_after = now + RETRY
        return None
    try:
        shown = view_slice(view)
    except Exception:
        logger.exception("Wrapped %s: media-intel's show answer could not be read", row.pk)
        row.sync_after = now + RETRY
        return None
    previous_state, previous_code = row.state, row.failure_code
    if (row.show or {}).get("destination"):
        shown["destination"] = row.show["destination"]
    row.show = shown
    row.state = MI_STATE[mi_state]
    reason = row.show["reason"]
    row.failure_code = row.failure_message = ""
    if mi_state == "needs_photo" and (previous_state, previous_code) == (State.NEEDS_PHOTO, "photo_expired"):
        # Read again after the photo we were sending was deleted at its deadline: still that photo's story.
        row.failure_code = "photo_expired"
    elif mi_state == "needs_photo":
        row.failure_code = "not_found_in_photos" if reason == "no_match" else "photo_unusable"
        row.failure_message = PHOTO_PROBLEMS.get(reason, "")
    if mi_state == "needs_photo":
        if row.show.get("photos_left") == 0:
            row.attempts = max(row.attempts, core.MAX_ATTEMPTS)
    elif mi_state == "needs_admin":
        row.failure_code = reason if reason in ATTENTION else "claimed"
        row.failure_message = core.FAILURE_MESSAGES[row.failure_code]
        if (previous_state, previous_code) != (row.state, row.failure_code):
            row.alert_due = "attention"
    elif mi_state == "failed":
        row.failure_code = "not_found_in_photos" if reason == "no_photos" else "could_not_make"
        row.failure_message = NO_PHOTOS if reason == "no_photos" else ""
    row.sync_after = now + READ_EVERY[row.state] if row.state in READ_EVERY else None
    if mi_state == "ready":
        row.sync_after = now
    if row.state != previous_state:
        core._event(row, "maker_state", state=row.state, previous=previous_state, show_state=mi_state,
                    reason=reason)
    return mi_state


def _check_show(row, view):
    """Bind each reply to this request before using its plan, media links or status."""
    show_id = _id(view.get("show_id"))
    if (not show_id or (row.show_id and show_id != str(row.show_id))
            or ("external_ref" in view and view["external_ref"] != str(row.pk))):
        raise mi.ShowError("unexpected_show", transient=False)
    if view.get("photo_consent", False) is not False:
        raise mi.ShowError("unexpected_character", transient=False)
    character = view.get("character")
    if character is not None:
        allowed = ("stock",) if view.get("state") == "ready" else ("stock", "pending")
        if not isinstance(character, dict) or character.get("source") not in allowed:
            raise mi.ShowError("unexpected_character", transient=False)
    return show_id


def _selection(row, people):
    """Bind the automatic match to just this show, without retaining a reusable person ID."""
    if not isinstance(people, list) or len(people) != 1 or not _id(people[0]):
        return None
    return salted_hmac("wrapped.review", f"{row.pk}/{row.show_id}/{people[0]}", algorithm="sha256").hexdigest()


def _eligible_plan(row, view, person):
    """Only the one strong match may supply photos, including after a retry."""
    _check_show(row, view)
    if view.get("state") != "review" or not person or _selection(row, view.get("people")) != person:
        raise ValueError("Unexpected match")
    return access.plan(view, _eligible_events(row), _id)


def _eligible_events(row):
    if row.consent_version in core.CHECK_IN_VERSIONS:
        return access.attendance(row.user, row.year)
    return access.year_events(row.year)


def _checked_events(row, view, person):
    """Exclude unrelated photos first. Verify the exact remaining set before starting."""
    selected, denied = _eligible_plan(row, view, person)
    if denied:
        _check_show(row, mi.confirm_show(row.show_id, remove_asset_ids=denied))
    current, remaining = _eligible_plan(row, mi.get_show(row.show_id), person)
    if remaining or current != selected:
        raise ValueError("Photo plan changed")
    # Only the event labels are kept, so a render is never started or delivered without them.
    return [{"event": label, "date": stamp} for label, stamp in sorted(set(current.values()))]


def _protected(row, view, now):
    """Advance the private show under the row lock. Never offer a member a gallery.

    A match token can authorise selection once, only under the automatic version
    of the notice. A lost render response is reconciled by reading the show.
    """
    previous = row.show or {}
    person = previous.get("selection_key")
    approved = previous.get("approved")
    try:
        state = view.get("state")
        _check_show(row, view)
        if state in ("confirm", "review"):
            # No previous consent, administrator decision or stale provider reply can
            # authorise another render. Older versions required manual selection.
            if (row.consent_version not in core.AUTOMATIC_VERSIONS or approved or row.selfie
                    or row.state not in (State.MATCHING, State.NEEDS_ATTENTION)):
                raise ValueError("No automatic start")
            if state == "confirm":
                strong = [c.get("person_id") for c in view.get("candidates", []) if c.get("band") == "strong"]
                selected = _selection(row, strong)
                if not selected or (person and selected != person):
                    return _apply(row, {"state": "needs_admin", "reason": "weak_match"}, now)
                person = selected
                view = mi.confirm_show(row.show_id, person_ids=strong)
                _check_show(row, view)
                if view.get("state") == "confirm":
                    return _apply(row, {"state": "needs_admin", "reason": "weak_match"}, now)
            if view.get("state") == "review":
                approved = _checked_events(row, view, person)
                view = mi.confirm_show(row.show_id, start=True, stock_character=True)
                _check_show(row, view)
                if view.get("state") not in ("queued", "making", "ready"):
                    raise ValueError("The provider did not accept the checked set")
        elif row.consent_version not in core.CAMERA_VERSIONS:
            raise ValueError("No camera check")
        rendering = view.get("state") in ("queued", "making", "ready")
        if rendering and not _still_allowed(row, approved):
            raise ValueError("Unverified render")
    except mi.ShowError as error:
        if not error.transient:
            return _apply(row, {"state": "failed", "reason": "render_failed"}, now)
        # Re-read the show before any further action. Once start was attempted
        # we will only follow the existing render, never submit another.
        row.show = {"approved": approved} if approved else {"selection_key": person}
        if previous.get("destination"):
            row.show["destination"] = previous["destination"]
        row.state, row.sync_after = State.MATCHING, now
        return None
    except (TypeError, ValueError, AttributeError, KeyError):
        return _apply(row, {"state": "failed", "reason": "no_photos"}, now)
    result = _apply(row, view, now)
    if result and rendering:
        row.show["approved"] = approved
    return result


def _still_allowed(row, events):
    if not events or row.consent_version not in core.CAMERA_VERSIONS:
        return False
    if row.consent_version not in core.CHECK_IN_VERSIONS:
        return True
    eligible = access.attendance(row.user, row.year)
    return all(access.allowed(event, eligible) for event in events)


def _end_show(row, reason):
    """Schedule the show's withdrawal in media-intel and forget it here. Returns the cleanup to run after commit.

    A start whose answer was lost is withdrawn by the request's reference, which also takes the show we know of.
    """
    prefix = show_withdrawal(row)
    if prefix is None:
        return None
    core._schedule(prefix)
    core._event(row, "show_withdrawn", reason=reason, by_reference=prefix.startswith(SHOW_CLEANUP + SHOW_REF),
                cleanup=prefix)
    row.show_id, row.show, row.sync_after = None, None, None
    return prefix


def _withdrawing(row):
    """Whether a withdrawal of an earlier show for this request, by its id or by the request, is still to be done."""
    ended = row.events.filter(kind="show_withdrawn").values_list("detail__cleanup", flat=True)
    prefixes = {shows_cleanup(row.pk), *(prefix for prefix in ended if isinstance(prefix, str))}
    return WrappedCleanup.objects.filter(prefix__in=prefixes).exists()


def _drop_photo(row, reason):
    """Schedule the stored photo's deletion. Returns the folder to purge after commit."""
    if not row.selfie:
        return None
    folder = core._folder(row.selfie)
    core._schedule(folder)
    row.selfie = row.selfie_expires_at = None
    core._event(row, "photo_deleted", reason=reason)
    return folder


def _after(request_id, purges, alert=False):
    for prefix in purges:
        if prefix:
            core.purge(prefix)
    if alert:
        core.deliver_alert(request_id)


# --------------------------------------------------------------- the photo

def show_request(row):
    """What ``start_wrapped_show`` is told about the member. Only what the video shows."""
    columns = (row.stats or {}).get("columns") or {}
    stats = [
        {"key": heading, "label": heading[:40], "value": _text(columns[heading], 40)}
        for heading, _ in COLUMNS if columns.get(heading) and heading not in LEVEL_UP
    ][:12]
    level_up = {field: _text(columns[heading], limit) for heading, (field, limit) in LEVEL_UP.items()
                if columns.get(heading)}
    badges = [
        {"id": str(badge["id"])[:80], "name": _text(badge.get("name"), 60)}
        for badge in (row.badges or [])[:60] if isinstance(badge, dict) and badge.get("id")
    ]
    return {
        "display_name": _text(row.display_name, 60) or FALLBACK_NAME,
        "external_ref": str(row.pk),
        "photo_consent": False,
        "year": row.year,
        "stats": stats,
        "badges": badges,
        "level_up": level_up,
    }


def match_once(photo):
    """Only release a verified frame to a non-retaining matcher."""
    try:
        return mi.send_photo(photo.read(), "image/jpeg")
    except mi.ShowError:
        raise core.WrappedError(
            "private_match_unavailable", "We couldn’t complete the camera check. Try again later.", 503,
        ) from None


def _abandon(row):
    """Retire even a lost start. No queue holds an image for later replay."""
    cleanup = _end_show(row, "interrupted")
    row.state, row.failure_code, row.sync_after = State.FAILED, "could_not_make", None
    row.save()
    return cleanup


def begin(request_id, query):
    """Start or retry using only a single-use match reference, under the row lock."""
    purges = []
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(
            pk=request_id, maker=MEDIA_INTEL, consent_version__in=core.AUTOMATIC_VERSIONS,
            state=State.MATCHING, selfie__isnull=True,
        ).first()
        if row is None:
            return
        now = timezone.now()
        try:
            if not same_destination(row):
                raise mi.ShowError("destination_changed", transient=False)
            if row.show_id:
                view = mi.another_photo(row.show_id, query)
            else:
                view = mi.start_show(query, **show_request(row))
            # Validate before accepting the provider's ID. A refused first
            # response must be cleaned up by our reference, never a foreign ID.
            show_id = _check_show(row, view)
            row.show_id, row.show = show_id, {"destination": mi.destination()}
            if _protected(row, view, now) == "failed":
                purges.append(_end_show(row, "failed"))
            row.save()
        except mi.ShowError:
            purges.append(_abandon(row))
    _after(request_id, purges)


def _lost(row):
    """The show was withdrawn in media-intel (by an owner) or is otherwise gone."""
    core._event(row, "show_gone", state=row.state)
    if (row.show or {}).get(UNCONFIRMED_START):
        # Another show may have been started for this request without our hearing of it.
        core._schedule(show_withdrawal(row))
    row.show_id, row.show, row.sync_after = None, None, None
    row.state, row.failure_code, row.failure_message = State.FAILED, "could_not_make", ""


def member_view(row):
    """The status fields that come from the show, for ``wrapped.status``."""
    view = {"candidates": [], "photos": [], "excluded_photos": [], "confirm_step": None, "queue": None}
    label = None
    if not is_media_intel(row):
        return view, label
    shown = row.show or {}
    if row.state in (State.QUEUED, State.MAKING) and shown.get("queue"):
        view["queue"] = dict(shown["queue"])
    if row.state == State.QUEUED and view["queue"] and view["queue"].get("position"):
        queue = view["queue"]
        label = "Your Wrapped is on its way."
        if queue.get("estimated_ready_seconds") is not None:
            minutes = max(1, -(-queue["estimated_ready_seconds"] // 60))
            label += f" About {minutes} minute{'s' if minutes != 1 else ''} until it's ready."
    if row.state == State.MAKING and shown.get("stage") in STAGES:
        label = STAGES[shown["stage"]]
    return view, label


# ------------------------------------------------------------------- worker

def _readable(rows, now):
    """Shows awaiting processing."""
    # A show waiting for a photo is read only when it was scheduled, such as after the photo we were still
    # sending was deleted at its deadline: media-intel may have taken it without our hearing back.
    return rows.filter(show_id__isnull=False, state__in=(*READ_EVERY, State.MATCHING, State.NEEDS_PHOTO),
                       sync_after__lte=now).exclude(state=State.MATCHING, selfie__isnull=False)


def sync(request_id):
    """Read one show and follow it. Returns whether the request was read."""
    now = timezone.now()
    purges, deliver_now = [], False
    with transaction.atomic():
        row = _readable(WrappedRequest.objects.select_for_update(skip_locked=True).filter(
            pk=request_id, maker=MEDIA_INTEL), now).first()
        if row is None:
            return False
        if not same_destination(row):
            row.sync_after = now + RETRY
            row.save(update_fields=["sync_after"])
            return False
        try:
            view = mi.get_show(row.show_id)
        except mi.ShowError as error:
            if error.gone:
                _lost(row)
            else:
                row.sync_after = now + RETRY
            row.save()
            return True
        mi_state = _protected(row, view, now)
        if mi_state == "ready":
            row.sync_after, deliver_now = now + DELIVERY_LEASE, True
        elif mi_state == "failed":
            purges.append(_end_show(row, "failed"))
        row.save()
        alert = bool(row.alert_due)
    _after(request_id, purges, alert)
    if deliver_now:
        deliver(request_id)
    return True


def deliver(request_id):
    """Check a made show's video and poster where media-intel keeps them, and make the request ready.

    The show is not withdrawn: its files are the member's video from now on, until the member, an operator or
    account deletion withdraws it.
    """
    row = WrappedRequest.objects.filter(pk=request_id, maker=MEDIA_INTEL, state=State.MAKING,
                                        show_id__isnull=False).first()
    if row is None or not same_destination(row):
        return False
    show_id = row.show_id
    try:
        view = mi.get_show(show_id)
        _check_show(row, view)
        if view.get("state") != "ready":
            WrappedRequest.objects.filter(pk=request_id, show_id=show_id).update(sync_after=timezone.now())
            return False
        if not _still_allowed(row, (row.show or {}).get("approved")):
            return _undeliverable(request_id, show_id, "no_photos")
        video, poster = _checked_files(view)
    except mi.ShowError as error:
        if error.transient:
            WrappedRequest.objects.filter(pk=request_id, show_id=show_id).update(
                sync_after=timezone.now() + RETRY)
            return False
        return _undeliverable(request_id, show_id, error.code)
    except Exception as error:
        logger.warning("Wrapped %s: checking the finished video failed (%s)", request_id, type(error).__name__)
        WrappedRequest.objects.filter(pk=request_id, show_id=show_id).update(sync_after=timezone.now() + RETRY)
        return False
    purges, delivered = [], False
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id).first()
        current = row is not None and row.state == State.MAKING and row.show_id == show_id
        # A withdrawal while the files were read has already ended the show. Check-in
        # wording requests also recheck that registration was not removed meanwhile.
        if current and not _still_allowed(row, (row.show or {}).get("approved")):
            purges.append(_fail_delivery(row, "no_photos"))
        elif current:
            if core._stored_folder(row.video):
                core._schedule(core._stored_folder(row.video), core.REPLACED_DELAY)
            purges.append(_drop_photo(row, "video_ready"))
            row.video, row.poster = video, poster
            row.state, row.ready_at, row.sync_after = State.READY, timezone.now(), None
            row.failure_code = row.failure_message = ""
            row.save()
            core._event(row, "video_ready", size_bytes=video["size_bytes"], maker=MEDIA_INTEL)
            delivered = True
    _after(request_id, purges)
    if delivered:
        logger.info("Wrapped %s: media-intel's video is ready", request_id)
    return delivered


def _checked_files(view):
    """Check the finished video and poster behind the show's links. Returns what the request keeps of them.

    What they are and how big, never a link. Only the video's first bytes are read: the member's player
    fetches the rest from media-intel. The file it serves must be exactly the size the show reports, which
    must be within ``MAX_VIDEO_BYTES``; a server that doesn't say how big the file is fails the check.
    """
    size = view.get("video_bytes")
    if type(size) is not int or not 0 < size <= core.MAX_VIDEO_BYTES:
        raise mi.ShowError("not_a_video", transient=False)
    head, served = mi.peek(view.get("video_url"), 8)
    if served != size:
        logger.warning("Wrapped show %s: the served video is %s bytes, the show says %s",
                       view.get("show_id"), "unknown" if served is None else served, size)
        raise mi.ShowError("not_a_video", transient=False)
    if head[4:8] != b"ftyp":
        raise mi.ShowError("not_a_video", transient=False)
    poster_file, poster_size, _ = mi.download(view.get("poster_url"), max_bytes=core.MAX_POSTER_BYTES)
    with poster_file:
        poster_data = poster_file.read()
    if not poster_data.startswith(b"\xff\xd8\xff"):
        raise mi.ShowError("not_a_poster", transient=False)
    video = {"source": MEDIA_INTEL, "content_type": core.VIDEO_TYPE, "size_bytes": size}
    poster = {"source": MEDIA_INTEL, "content_type": core.POSTER_TYPE, "size_bytes": poster_size, **_size(poster_data)}
    return video, poster


def in_media_intel(ref):
    """Whether a stored video or poster reference points at a show's file in media-intel."""
    return isinstance(ref, dict) and ref.get("source") == MEDIA_INTEL


def media_link(row, kind):
    """A fresh media-intel link to a ready show's ``video`` or ``poster``, for a member or visitor to follow now.

    Raises ``ShowError``. A show withdrawn in media-intel (by an owner there) fails the request, which then has
    no video to offer. One link is handed out again for ``LINK_REUSE`` seconds, so a busy share page asks
    media-intel at most that often; it is never kept longer or written anywhere else.
    """
    if row is not None and row.maker == PEOPLE:
        from . import wrapped_people

        return wrapped_people.media_link(row, kind)
    if kind not in ("video", "poster") or not in_media_intel(getattr(row, kind, None)):
        raise mi.ShowError("not_in_media_intel", transient=False)
    if row.state != State.READY or not row.show_id or not same_destination(row):
        raise mi.ShowError("not_ready", transient=False)
    key = f"wrapped:media-link:{row.pk}:{row.show_id}:{kind}"
    link = _reused(key)
    if link:
        return link
    try:
        view = mi.get_show(row.show_id)
        _check_show(row, view)
        if view.get("state") != "ready":
            raise mi.ShowError("not_ready", transient=True)
        link = mi.checked_link(view.get(f"{kind}_url"))
    except mi.ShowError as error:
        if error.gone:
            _gone_after_ready(row.pk, row.show_id)
        else:
            logger.warning("Wrapped %s: media-intel gave no %s link (%s)", row.pk, kind, error.code)
        raise
    try:
        cache.set(key, link, LINK_REUSE)
    except Exception:
        logger.warning("Wrapped %s: a %s link could not be kept for reuse", row.pk, kind)
    return link


def _reused(key):
    """A link handed out in the last ``LINK_REUSE`` seconds, or None, also when the cache is unreachable."""
    try:
        return cache.get(key)
    except Exception:
        return None


def _gone_after_ready(request_id, show_id):
    """The ready show was withdrawn in media-intel: its video is gone, so the request fails and stops sharing."""
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(
            pk=request_id, show_id=show_id, state=State.READY).first()
        if row is None:
            return
        _lost(row)
        row.video = row.poster = row.share_code = row.shared_at = row.ready_at = None
        row.save()


def _size(jpeg):
    from PIL import Image

    try:
        with Image.open(io.BytesIO(jpeg)) as picture:
            width, height = picture.size
    except Exception:
        return {}
    return {"width": width, "height": height} if 0 < width <= core.MAX_SIDE and 0 < height <= core.MAX_SIDE else {}


def _fail_delivery(row, code):
    """Fail a locked request and schedule the processor copy for removal after commit."""
    logger.warning("Wrapped %s: media-intel's files could not be kept (%s)", row.pk, code)
    cleanup = _end_show(row, code)
    row.state, row.failure_code, row.failure_message = State.FAILED, "could_not_make", ""
    core._event(row, "maker_state", state=row.state, previous=State.MAKING, show_state="ready", reason=code)
    row.save()
    return cleanup


def _undeliverable(request_id, show_id, code):
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id, show_id=show_id).first()
        if row is None or row.state != State.MAKING:
            return False
        cleanup = _fail_delivery(row, code)
    _after(request_id, [cleanup])
    return False


def tick():
    """Recover interrupted starts by reference. Never look for stored camera frames."""
    now = timezone.now()
    rows = WrappedRequest.objects.filter(maker=MEDIA_INTEL, consent_version__in=core.CAMERA_VERSIONS)
    stale = rows.filter(state=State.MATCHING, show_id__isnull=True, sync_after__lte=now)
    for pk in list(stale.values_list("pk", flat=True)[:PER_TICK]):
        cleanup = None
        with transaction.atomic():
            row = stale.select_for_update(skip_locked=True).filter(pk=pk).first()
            if row:
                cleanup = _abandon(row)
        _after(pk, [cleanup])
    due = list(_readable(rows, now).order_by("sync_after").values_list("pk", flat=True)[:PER_TICK])
    return {"photos_sent": 0, "shows_read": _each(sync, due)}


def _each(step, request_ids):
    """Run one worker step per request, so one that breaks never stops the rest of the pass."""
    done = 0
    for pk in request_ids:
        try:
            done += step(pk)
        except Exception:
            logger.exception("Wrapped %s: the worker's %s failed", pk, step.__name__)
            WrappedRequest.objects.filter(pk=pk).update(sync_after=timezone.now() + RETRY)
    return done


def worker_status():
    now = timezone.now()
    rows = WrappedRequest.objects.filter(maker=MEDIA_INTEL)
    return {
        "shows_live": rows.filter(show_id__isnull=False).count(),
        "shows_due": _readable(rows, now).count(),
        "photos_to_send": rows.filter(state=State.MATCHING, selfie__isnull=False).count(),
        "shows_to_withdraw": WrappedCleanup.objects.filter(prefix__startswith=SHOW_CLEANUP).count(),
    }


def withdraw_show(target):
    """For ``wrapped.purge``: withdraw one show in media-intel, or every show for a request (``SHOW_REF``)."""
    target, _, destination = target.partition("@")
    if destination and destination != mi.destination():
        raise mi.ShowError("cleanup_destination_changed", transient=True)
    if target.startswith(SHOW_REF):
        mi.withdraw_shows_for(target[len(SHOW_REF):])
    else:
        mi.withdraw_show(target)
