"""MLAI Wrapped made by media-intel: the automatic maker behind a rollout flag.

While ``COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED`` is on, a request that
starts (or starts again after failing) is made by a media-intel Wrapped show
(media-intel's ``specs/036-wrapped-show-job/spec.md``) instead of the
operator's queue. A request keeps the maker it started with, so turning the
flag on or off never moves a request that is already under way.

The life of a media-intel request:

1. ``start`` stores the member's photo as in step 1 and sets ``matching``.
   ``forward`` (straight away, and again from the worker until it gets
   through) hands it to media-intel as a face query and starts the show with
   the stats, badges, name and the pixel-character consent, or gives a
   waiting show another photo. Once media-intel has the photo the backend's
   copy is deleted.
2. The show's answer sets the request's state (``MI_STATE``). The member
   chooses who they are and which photos to leave out through ``confirm``;
   their thumbnails come through ``thumbnail``, so a client never sees a
   media-intel address.
3. The worker reads the show (``sync``) until it is made, then copies the
   video and poster into the backend's private storage (``deliver``).
4. Withdrawing, an account deletion or a show that failed schedules
   ``withdraw_wrapped_show`` as a ``WrappedCleanup`` entry, retried until
   media-intel confirms it. When a start may have reached media-intel without
   its answer reaching us (``UNCONFIRMED_START``), the withdrawal names the
   request (``external_ref``) instead, so a show we never heard of goes too.
   No new show is started for the request while any withdrawal of an earlier
   show of it is still to be done, as media-intel knows both by the same
   ``external_ref``.

Every photo carries the member's own deadline for it (``photo_expires_at``,
the time of their last upload plus the retention period), never a later one,
so a photo that waited here does not get a fresh day in media-intel.

The show is told the member's display name, their stats and shareable badges,
the year and the request id (as ``external_ref``), never their account or
contact details. Nothing here sets an image budget or spending limit: a drawn
character is paid for only up to media-intel's own estimate, otherwise the
stock character is used.

Calls to media-intel run while the request row is locked, so the member, the
worker and an operator never act on one show at once. File copies run outside
any transaction.
"""

from __future__ import annotations

import io
import logging
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from . import media_intel_shows as mi
from . import wrapped as core
from . import wrapped_storage as store
from .wrapped_models import (
    MEDIA_INTEL, SHOW_CLEANUP, SHOW_REF, UNCONFIRMED_START, WrappedCleanup, WrappedRequest, show_withdrawal,
    shows_cleanup,
)
from .wrapped_stats import COLUMNS, FALLBACK_NAME

logger = logging.getLogger(__name__)
State = WrappedRequest.State

# media-intel's show state -> the request's state. A ready show stays "making" until its files are copied.
MI_STATE = {
    "needs_photo": State.NEEDS_PHOTO,
    "confirm": State.CONFIRM,
    "review": State.CONFIRM,
    "needs_admin": State.NEEDS_ATTENTION,
    "queued": State.QUEUED,
    "making": State.MAKING,
    "ready": State.MAKING,
    "failed": State.FAILED,
}
# How long the worker waits before reading a show again, by the request's state.
READ_EVERY = {
    State.CONFIRM: timedelta(minutes=10),
    State.NEEDS_ATTENTION: timedelta(minutes=2),
    State.QUEUED: timedelta(minutes=1),
    State.MAKING: timedelta(seconds=30),
}
RETRY = timedelta(minutes=2)
# Held while the video is being copied, so a second worker pass does not copy it again.
DELIVERY_LEASE = timedelta(minutes=15)
# Refused starts in a row before an admin is asked to look.
MAX_REFUSALS = 3
LINKS_TTL_SECONDS = 45
MAX_THUMBNAIL_BYTES = 4 * 1024 * 1024
MAX_NUMBERS = 2000
PER_TICK = 10
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Stats that travel as the level-up scene rather than as stat slides, with media-intel's length limits.
LEVEL_UP = {"Level": ("level", 12), "Rank": ("rank", 40)}

PHOTO_PROBLEMS = {
    "no_face": "We couldn't see a face in that photo. Try one where your face is clear.",
    "several_faces": "That photo has more than one person in it. Send one of just you.",
    "face_too_small": "Your face is too small in that photo. Try a closer one.",
    "face_blurred": "That photo is a little blurry. Try a sharper one.",
    "face_turned_away": "Try a photo where you're facing the camera.",
    "no_match": "We couldn't find you in this year's event photos. Try another photo of you.",
}
# Why a show waits for an admin; the member's words are ``wrapped.FAILURE_MESSAGES``.
ATTENTION = ("weak_match", "claimed", "could_not_start")
NO_PHOTOS = "None of your event photos can be used for a video right now."
STAGES = {
    "character": "Drawing your character…",
    "rendering": "Making your video…",
    "storing": "Almost done…",
}
NOT_QUEUED = "Your photos changed. Check them again, then make your video."


def enabled():
    return bool(getattr(settings, "COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ENABLED", False))


def is_media_intel(row):
    return row is not None and row.maker == MEDIA_INTEL


def _id(value):
    return value if isinstance(value, str) and UUID.match(value) else None


def _text(value, limit):
    return " ".join(str(value or "").split())[:limit]


def _count(value):
    return value if type(value) is int and value >= 0 else None


# ------------------------------------------------------------- the show's answer

def view_slice(view, previous=None):
    """The member-facing part of a show's answer, to store with the request.

    Ids, bands, events, the queue and the stage: never a link, a name, a score
    or a face box. Each thumbnail gets a number that stays the same for the
    life of the request, so a client's grid never shows another picture under
    a number it already has.
    """
    numbers = dict((previous or {}).get("numbers") or {})
    offered = set((previous or {}).get("offered") or [])
    following = max(numbers.values(), default=0) + 1

    def number(key):
        nonlocal following
        if key not in numbers and len(numbers) < MAX_NUMBERS:
            numbers[key] = following
            following += 1
        return numbers.get(key)

    state = view.get("state")
    out = {"state": state, "reason": _text(view.get("reason"), 40), "numbers": numbers}
    character = view.get("character")
    if isinstance(character, dict) and character.get("source") in ("drawn", "stock", "pending"):
        out["character"] = character["source"]
    if state == "needs_photo":
        out["photos_left"] = _count(view.get("photos_left"))
    if state == "confirm":
        candidates = []
        for item in view.get("candidates") or []:
            person = _id(item.get("person_id")) if isinstance(item, dict) else None
            if person is None:
                continue
            faces = [number(f"face:{person}:{face.get('asset_id')}") for face in (item.get("faces") or [])[:3]
                     if isinstance(face, dict) and _id(face.get("asset_id"))]
            candidates.append({
                "id": person,
                "band": item.get("band") if item.get("band") in ("strong", "possible") else "possible",
                "chosen": item.get("chosen") is True,
                "faces": [n for n in faces if n],
            })
        out["candidates"] = candidates
        offered |= {candidate["id"] for candidate in candidates}
    if state == "review":
        photos = []
        for event in view.get("events") or []:
            if not isinstance(event, dict):
                continue
            for photo in event.get("photos") or []:
                asset = _id(photo.get("asset_id")) if isinstance(photo, dict) else None
                n = number(f"photo:{asset}") if asset else None
                if n:
                    photos.append({
                        "id": asset, "number": n, "event": _text(event.get("title"), 120),
                        "date": _text(event.get("date"), 40),
                        "shot": photo.get("shot") if photo.get("shot") in ("solo", "group") else "",
                    })
        out["photos"] = photos
        out["people"] = [p for p in (view.get("people") or []) if _id(p)]
        offered |= set(out["people"])
        out["excluded"] = [a for a in (view.get("removed_asset_ids") or []) if _id(a)]
        if view.get("queued") is False:
            out["not_queued"] = True
    if state in ("queued", "making") and isinstance(view.get("queue"), dict):
        queue = view["queue"]
        out["queue"] = {
            "position": _count(queue.get("position")),
            "ahead": _count(queue.get("ahead")),
            "estimated_start_seconds": _count(queue.get("estimated_start_secs")),
            "estimated_ready_seconds": _count(queue.get("estimated_ready_secs")),
        }
    if state == "making" and view.get("stage") in STAGES:
        out["stage"] = view["stage"]
    out["offered"] = sorted(offered)
    if (previous or {}).get(UNCONFIRMED_START):
        out[UNCONFIRMED_START] = True
    return out


def _links(view):
    """Thumbnail key -> the fresh 60-second link in this answer, keyed as ``view_slice`` numbers them."""
    links = {}
    for item in view.get("candidates") or []:
        person = _id(item.get("person_id")) if isinstance(item, dict) else None
        for face in (item.get("faces") or [])[:3] if person else []:
            if isinstance(face, dict) and _id(face.get("asset_id")) and isinstance(face.get("url"), str):
                links[f"face:{person}:{face['asset_id']}"] = face["url"]
    for event in view.get("events") or []:
        for photo in (event.get("photos") or []) if isinstance(event, dict) else []:
            if isinstance(photo, dict) and _id(photo.get("asset_id")) and isinstance(photo.get("url"), str):
                links[f"photo:{photo['asset_id']}"] = photo["url"]
    return links


def _apply(row, view, now):
    """Set the request from the show's answer. Returns media-intel's state, or None for a state it does not
    know or an answer it cannot read (the request is left as it was and read again later). The caller saves."""
    mi_state = view.get("state")
    if mi_state not in MI_STATE:
        logger.warning("Wrapped %s: media-intel's show is in a state we don't know (%.40r)", row.pk, mi_state)
        row.sync_after = now + RETRY
        return None
    try:
        shown = view_slice(view, row.show)
    except Exception:
        logger.exception("Wrapped %s: media-intel's show answer could not be read", row.pk)
        row.sync_after = now + RETRY
        return None
    previous_state, previous_code = row.state, row.failure_code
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


def _unconfirmed(row):
    """A start may have reached media-intel though its answer did not reach us. Remember it until the show ends."""
    if not (row.show or {}).get(UNCONFIRMED_START):
        row.show = {**(row.show or {}), UNCONFIRMED_START: True}
        core._event(row, "start_unconfirmed")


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
        "photo_consent": bool(row.character),
        "year": row.year,
        "stats": stats,
        "badges": badges,
        "level_up": level_up,
    }


def forward(request_id):
    """Hand the stored photo to media-intel: a new show, or another photo for the show waiting on one.

    Returns whether media-intel has it. Safe to call from the member's request
    and the worker at once: the second finds the row locked or already moved on.
    """
    now = timezone.now()
    purges, alert, sent = [], False, False
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update(skip_locked=True).filter(
            pk=request_id, maker=MEDIA_INTEL, state=State.MATCHING,
        ).first()
        if (row is None or not row.selfie or (row.selfie_expires_at and row.selfie_expires_at <= now)
                or (row.show_id is None and row.snapshot_at is None)):
            return False
        if row.show_id is None and _withdrawing(row):
            # An earlier show for this request is still being withdrawn. A new start shares its reference, so
            # media-intel could hand that show back or withdraw the new one with it: start once that is done.
            row.sync_after = now + RETRY
            row.save()
            return False
        starting = False
        try:
            data = store.read(row.selfie, core.MAX_PHOTO_BYTES)
            query = mi.send_photo(data, row.selfie.get("content_type") or "image/jpeg")
            if row.show_id:
                view = mi.another_photo(row.show_id, query, photo_expires_at=row.selfie_expires_at)
            else:
                starting = True
                view = mi.start_show(query, **show_request(row), photo_expires_at=row.selfie_expires_at)
                show_id = _id(view.get("show_id"))
                if show_id is None:
                    raise mi.ShowError("unreadable", transient=True)
                row.show_id = show_id
        except mi.ShowError as error:
            if starting and error.transient:
                _unconfirmed(row)
            if not error.transient and row.show_id:
                # The show no longer takes a photo (an owner let it go on, or it is gone): follow it instead.
                purges.append(_drop_photo(row, "not_taken"))
                alert = _follow(row, now, purges)
            elif not error.transient:
                alert = _refused(row, error, now, purges)
            else:
                row.sync_after = now + RETRY
            row.save()
        except Exception:
            logger.exception("Wrapped %s: sending the photo to media-intel failed", row.pk)
            if starting:
                _unconfirmed(row)
            row.sync_after = now + RETRY
            row.save()
        else:
            sent = True
            refusals = (row.show or {}).get("refusals", 0)
            core._event(row, "photo_sent_to_maker", attempt=row.attempts, after_refusals=refusals)
            mi_state = _apply(row, view, now)
            purges.append(_drop_photo(row, "sent_to_maker"))
            if mi_state == "failed":
                purges.append(_end_show(row, "failed"))
            alert = bool(row.alert_due)
            row.save()
    _after(request_id, purges, alert)
    if sent:
        logger.info("Wrapped %s: photo %s handed to media-intel", request_id, row.attempts)
    return sent


def _refused(row, error, now, purges):
    """media-intel read the start and said no. Retry a few times, then ask an admin."""
    show = dict(row.show or {})
    show["refusals"] = show.get("refusals", 0) + 1
    row.show = show
    core._event(row, "maker_refused", refusals=show["refusals"], message=error.message)
    logger.warning("Wrapped %s: media-intel refused the start (%s in a row)", row.pk, show["refusals"])
    if show["refusals"] < MAX_REFUSALS:
        row.sync_after = now + RETRY * show["refusals"]
        return False
    purges.append(_drop_photo(row, "maker_refused"))
    row.state, row.sync_after = State.NEEDS_ATTENTION, None
    row.failure_code, row.failure_message = "could_not_start", core.FAILURE_MESSAGES["could_not_start"]
    row.alert_due = "attention"
    return True


def _follow(row, now, purges):
    """Read the show and take its state. Returns whether an admin alert is owed."""
    try:
        view = mi.get_show(row.show_id)
    except mi.ShowError as error:
        if error.gone:
            _lost(row)
        else:
            row.sync_after = now + RETRY
        return False
    if _apply(row, view, now) == "failed":
        purges.append(_end_show(row, "failed"))
    return bool(row.alert_due)


def _lost(row):
    """The show was withdrawn in media-intel (by an owner) or is otherwise gone."""
    core._event(row, "show_gone", state=row.state)
    if (row.show or {}).get(UNCONFIRMED_START):
        # Another show may have been started for this request without our hearing of it.
        core._schedule(shows_cleanup(row.pk))
    row.show_id, row.show, row.sync_after = None, None, None
    row.state, row.failure_code, row.failure_message = State.FAILED, "could_not_make", ""


# ---------------------------------------------------------------- member steps

def confirm(user, *, people, exclude_photos, make):
    """The member's answers: who they are, which photos to leave out, and "make it". Returns the row."""
    now = timezone.now()
    purges = []
    with transaction.atomic():
        core._lock_user(user)
        row = core.current(user, lock=True)
        if row is None or row.state != State.CONFIRM or not row.show_id:
            raise core._wrong_state(row.state if row is not None else "none")
        answers = _answers(row.show or {}, people, exclude_photos, make)
        if not answers:
            return row
        try:
            view = _confirm_call(row, answers)
        except mi.ShowError as error:
            if error.gone:
                _lost(row)
                row.save()
                return row
            if error.transient:
                raise core.WrappedError(
                    "maker_unavailable", "We couldn't reach the video maker. Please try again.", 503,
                ) from None
            logger.warning("Wrapped %s: media-intel refused the confirm", row.pk)
            raise core.WrappedError(
                "confirm_refused", "That didn't work. Check your choices and try again.", 409, state=row.state,
            ) from None
        core._event(row, "confirmed", actor=user, people=len(answers.get("person_ids") or []),
                    removed=len(answers.get("remove_asset_ids") or []),
                    restored=len(answers.get("restore_asset_ids") or []), make=bool(answers.get("start")))
        if _apply(row, view, now) == "failed":
            purges.append(_end_show(row, "failed"))
        row.save()
    cache.delete(_links_key(row.pk))
    _after(row.pk, purges, bool(row.alert_due))
    return row


def _answers(shown, people, exclude_photos, make):
    """The ``confirm_wrapped_show`` arguments for what the member sent, checked against what they were shown."""
    if any(not _id(value) for value in [*people, *exclude_photos]) or make not in (True, False):
        raise core._invalid()
    if shown.get("state") == "confirm":
        offered = {candidate["id"] for candidate in shown.get("candidates") or []}
        if not people or not set(people) <= offered:
            raise core._invalid("Choose which of these people are you.")
        if exclude_photos or make:
            raise core._invalid("Choose who you are first, then check your photos.")
        return {"person_ids": sorted(set(people))}
    if not set(people) <= set(shown.get("offered") or []):
        raise core._invalid("Choose which of these people are you.")
    answers = {}
    if people and sorted(set(people)) != sorted(shown.get("people") or []):
        answers["person_ids"] = sorted(set(people))
    planned = {photo["id"] for photo in shown.get("photos") or []}
    excluded, wanted = set(shown.get("excluded") or []), set(exclude_photos)
    if not wanted <= planned | excluded:
        raise core._invalid("Some of those photos aren't in your Wrapped.")
    if wanted - excluded:
        answers["remove_asset_ids"] = sorted(wanted - excluded)
    if excluded - wanted:
        answers["restore_asset_ids"] = sorted(excluded - wanted)
    if make:
        answers["start"] = True
    return answers


def _confirm_call(row, answers):
    """Confirm, paying for a drawn character only up to media-intel's own estimate; else the stock character."""
    view = mi.confirm_show(row.show_id, **answers)
    if not answers.get("start") or view.get("started") is not False:
        return view
    estimate = view.get("estimate_usd")
    if row.character and type(estimate) in (int, float) and estimate >= 0:
        try:
            paid = mi.confirm_show(row.show_id, **answers, max_cost_usd=estimate)
        except mi.ShowError as error:
            if error.transient or error.gone:
                raise
            paid = None
        if paid is not None and paid.get("started") is not False:
            return paid
    core._event(row, "stock_character", reason="consent" if not row.character else "estimate")
    return mi.confirm_show(row.show_id, **answers, stock_character=True)


def _links_key(request_id):
    return f"community_chat:wrapped:show_links:{request_id}"


def thumbnail(row, number):
    """(bytes, content type) of one picture the member is being shown, fetched through media-intel's link."""
    missing = core.WrappedError("photo_not_found", "That photo isn't available.", 404)
    shown = row.show or {}
    key = next((key for key, value in (shown.get("numbers") or {}).items() if value == number), None)
    current = {face for candidate in shown.get("candidates") or [] for face in candidate.get("faces") or []}
    current |= {photo["number"] for photo in shown.get("photos") or []}
    if row.state != State.CONFIRM or not row.show_id or key is None or number not in current:
        raise missing
    links = cache.get(_links_key(row.pk)) or {}
    if key not in links:
        try:
            links = _links(mi.get_show(row.show_id))
        except mi.ShowError as error:
            if error.gone:
                raise missing from None
            raise core.WrappedError(
                "maker_unavailable", "We couldn't reach the video maker. Please try again.", 503,
            ) from None
        cache.set(_links_key(row.pk), links, LINKS_TTL_SECONDS)
    if key not in links:
        raise missing
    try:
        body, _, _ = mi.download(links[key], max_bytes=MAX_THUMBNAIL_BYTES)
    except mi.ShowError:
        cache.delete(_links_key(row.pk))
        raise core.WrappedError("maker_unavailable", "That photo couldn't be loaded. Please try again.", 503) from None
    with body:
        data = body.read()
    content_type = _picture_type(data)
    if content_type is None:
        raise missing
    return data, content_type


def _picture_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def member_view(row):
    """The status fields that come from the show, for ``wrapped.status``."""
    view = {"candidates": [], "photos": [], "excluded_photos": [], "confirm_step": None, "queue": None}
    label = None
    if not is_media_intel(row):
        return view, label
    shown = row.show or {}
    if row.state == State.CONFIRM and shown.get("state") == "confirm":
        view["confirm_step"] = "people"
        view["candidates"] = [
            {"id": c["id"], "band": c["band"], "chosen": c["chosen"], "faces": [{"number": n} for n in c["faces"]]}
            for c in shown.get("candidates") or []
        ]
    elif row.state == State.CONFIRM and shown.get("state") == "review":
        view["confirm_step"] = "photos"
        view["photos"] = [dict(photo) for photo in shown.get("photos") or []]
        view["excluded_photos"] = list(shown.get("excluded") or [])
        label = NOT_QUEUED if shown.get("not_queued") else "These are your photos. Remove any you'd rather leave out."
    if row.state in (State.QUEUED, State.MAKING) and shown.get("queue"):
        view["queue"] = dict(shown["queue"])
    if row.state == State.QUEUED and view["queue"] and view["queue"].get("position"):
        queue = view["queue"]
        label = f"You're number {queue['position']} in the queue."
        if queue.get("estimated_ready_seconds") is not None:
            minutes = max(1, -(-queue["estimated_ready_seconds"] // 60))
            label += f" About {minutes} minute{'s' if minutes != 1 else ''} until it's ready."
    if row.state == State.MAKING and shown.get("stage") in STAGES:
        label = STAGES[shown["stage"]]
    return view, label


# ------------------------------------------------------------------- worker

def _readable(rows, now):
    """Shows due a read: waiting on media-intel, or sent a photo and not yet in a state we know."""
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
        try:
            view = mi.get_show(row.show_id)
        except mi.ShowError as error:
            if error.gone:
                _lost(row)
            else:
                row.sync_after = now + RETRY
            row.save()
            return True
        mi_state = _apply(row, view, now)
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
    """Copy a made show's video and poster into private storage and make the request ready."""
    row = WrappedRequest.objects.filter(pk=request_id, maker=MEDIA_INTEL, state=State.MAKING,
                                        show_id__isnull=False).first()
    if row is None:
        return False
    show_id, folder = row.show_id, None
    try:
        view = mi.get_show(show_id)
        if view.get("state") != "ready":
            WrappedRequest.objects.filter(pk=request_id, show_id=show_id).update(sync_after=timezone.now())
            return False
        video, poster = _copy(row, view)
        folder = core._folder(video)
    except mi.ShowError as error:
        if error.transient:
            WrappedRequest.objects.filter(pk=request_id, show_id=show_id).update(
                sync_after=timezone.now() + RETRY)
            return False
        return _undeliverable(request_id, show_id, error.code)
    except Exception:
        logger.exception("Wrapped %s: copying the finished video failed", request_id)
        WrappedRequest.objects.filter(pk=request_id, show_id=show_id).update(sync_after=timezone.now() + RETRY)
        return False
    purges = []
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id).first()
        if row is None or row.state != State.MAKING or row.show_id != show_id:
            # Withdrawn or moved on while copying: the copy goes with its scheduled cleanup.
            core._schedule(folder)
            purges.append(folder)
        else:
            if row.video:
                core._schedule(core._folder(row.video), core.REPLACED_DELAY)
            purges.append(_drop_photo(row, "video_ready"))
            row.show = view_slice(view, row.show)
            row.video, row.poster = video, poster
            row.state, row.ready_at, row.sync_after = State.READY, timezone.now(), None
            row.failure_code = row.failure_message = ""
            row.save()
            WrappedCleanup.objects.filter(prefix=folder).delete()
            core._event(row, "video_ready", size_bytes=video["size_bytes"], maker=MEDIA_INTEL,
                        character=row.show.get("character", ""))
    _after(request_id, purges)
    logger.info("Wrapped %s: media-intel's video copied", request_id)
    return True


def _copy(row, view):
    """Download both files and store them under a new show folder. Returns their storage references.

    The links live 60 seconds and a large video can take longer than that to download, so the show is read
    again for a fresh poster link once the video is in.
    """
    video_file, video_size, _ = mi.download(view.get("video_url"), max_bytes=core.MAX_VIDEO_BYTES)
    with video_file:
        if video_file.read(8)[4:8] != b"ftyp":
            raise mi.ShowError("not_a_video", transient=False)
        fresh = mi.get_show(row.show_id)
        if fresh.get("state") != "ready":
            raise mi.ShowError("not_ready", transient=True)
        poster_file, poster_size, _ = mi.download(fresh.get("poster_url"), max_bytes=core.MAX_POSTER_BYTES)
        with poster_file:
            poster_data = poster_file.read()
        if not poster_data.startswith(b"\xff\xd8\xff"):
            raise mi.ShowError("not_a_poster", transient=False)
        poster = {"content_type": core.POSTER_TYPE, "size_bytes": poster_size, **_size(poster_data)}
        folder = store.show_prefix(row.pk, secrets.token_hex(8))
        core._schedule(folder, core.ORPHAN_DELAY)
        video_file.seek(0)
        video = store.put(folder + "video.mp4", video_file, core.VIDEO_TYPE)
    video.update(content_type=core.VIDEO_TYPE, size_bytes=video_size)
    poster.update(store.put(folder + "poster.jpg", io.BytesIO(poster_data), core.POSTER_TYPE))
    return video, poster


def _size(jpeg):
    from PIL import Image

    try:
        with Image.open(io.BytesIO(jpeg)) as picture:
            width, height = picture.size
    except Exception:
        return {}
    return {"width": width, "height": height} if 0 < width <= core.MAX_SIDE and 0 < height <= core.MAX_SIDE else {}


def _undeliverable(request_id, show_id, code):
    """media-intel's files were not a video and poster we can keep: fail and withdraw the show."""
    logger.warning("Wrapped %s: media-intel's files could not be kept (%s)", request_id, code)
    purges = []
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id, show_id=show_id).first()
        if row is None or row.state != State.MAKING:
            return False
        purges.append(_end_show(row, code))
        row.state, row.failure_code, row.failure_message = State.FAILED, "could_not_make", ""
        core._event(row, "maker_state", state=row.state, previous=State.MAKING, show_state="ready", reason=code)
        row.save()
    _after(request_id, purges)
    return False


def tick():
    """Send waiting photos and read due shows, a bounded number each pass."""
    now = timezone.now()
    rows = WrappedRequest.objects.filter(maker=MEDIA_INTEL)
    waiting = list(rows.filter(state=State.MATCHING, selfie__isnull=False).exclude(
        sync_after__gt=now).order_by("updated_at").values_list("pk", flat=True)[:PER_TICK])
    due = list(_readable(rows, now).order_by("sync_after").values_list("pk", flat=True)[:PER_TICK])
    return {"photos_sent": _each(forward, waiting), "shows_read": _each(sync, due)}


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
    if target.startswith(SHOW_REF):
        mi.withdraw_shows_for(target[len(SHOW_REF):])
    else:
        mi.withdraw_show(target)
