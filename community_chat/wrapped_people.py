"""MLAI Wrapped from the member's tagged person in media-intel (the people route).

The captain tags people by name in media-intel's People and makes Wrapped cuts
for them there (``create_wrapped``). A member's Wrapped is that person's cut:

1. The member is matched to a tagged person by name (``match``): their Chat
   profile name and account name, normalised for case, spacing, punctuation
   and honorifics, must point at exactly one tagged person. An operator can
   set the link instead (``wrapped_people_report --link``, or ``wrapped_link_emails`` by the member's email,
   which needs no request and no photo-match consent first). Several people
   with the name are never guessed between: the request waits for an admin
   and the report lists it. When nobody has the name, the member's one photo
   finds them (``find_by_photo``, media-intel's disposable Australian match):
   a single strong match to an unnamed person is named with the member's name
   and linked; a named one, or several, waits for an admin; a weak or no match
   asks for another photo.
2. The person's newest Wrapped cut is reused. Only when they have none is one
   made with ``create_wrapped``, paced and scored like the existing ones, and
   its animated cards and music placed (``place_wrapped_cards``).
3. The cut's full render (``start_render``, which hands back a render already
   done for the same version) is checked once and becomes the member's video.
   Its file stays in media-intel: a member or visitor is sent on to a fresh
   60-second download link each time (``media_link``), never a stored one.
   The poster is the generic share card (``wrapped_card``), never a frame.

The link lives in ``WrappedRequest.show`` (``{"route": "people", ...}``) and
the cut's id in ``show_id``, so the member API and its links are unchanged.

Deleting the member's Wrapped, or their account, deletes it in media-intel
(``delete_wrapped``): the cut with its versions and renders, its animated cards
and its made music, whether the cut was made here or found already made for
their person. A name this request's photo match wrote onto the person goes with
it (or alone, before any cut was chosen, and on a relink), unless someone has
renamed them since; a name an operator gave stays. The deletion is a
``WrappedCleanup`` (``deletion``), so it outlives the request and the account,
and the worker retries it until media-intel confirms; it keeps the name at most
``NAME_KEPT_FOR``.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import namedtuple
from datetime import datetime, timedelta, timezone as dt_timezone

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from . import media_intel_shows as mi
from .wrapped_models import MEDIA_INTEL, PEOPLE, WRAPPED_DELETE, WrappedCleanup, WrappedEvent, WrappedRequest

logger = logging.getLogger(__name__)
State = WrappedRequest.State

ROUTE = "people"
# Words that are not part of whom a name points at.
HONORIFICS = {"dr", "prof", "professor", "mr", "mrs", "ms", "miss", "mx", "sir", "dame", "a/prof", "assoc"}
UNKNOWN = re.compile(r"^unknown person\b", re.IGNORECASE)
# "Alan Philip - MLAI Wrapped 2026": the name a cut was made for.
CUT_NAME = re.compile(r"^(?P<name>.+?)\s+[-\u2013\u2014]\s+MLAI Wrapped\b", re.IGNORECASE)
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

READ_EVERY = timedelta(seconds=30)
RETRY = timedelta(minutes=2)
# Held while the finished render is checked, so a second worker pass does not check it again.
DELIVERY_LEASE = timedelta(minutes=15)
# How many reads a new cut waits for its animated cards and music before it is rendered anyway.
CARD_WAITS = 40
PER_TICK = 10
LINK_REUSE = 20
# media-intel's database struggled under load: at most one create_wrapped or start_render this often, across workers.
HEAVY_GAP = 30
HEAVY_KEY = "wrapped:people:heavy-call"
# A member's status read matches them against People kept this long, so polling never reads People each time.
DIRECTORY_FOR = 60
DIRECTORY_KEY = "wrapped:people:directory"
# While nothing is kept, one status read at a time reads People; the others wait for it.
DIRECTORY_READ_KEY = "wrapped:people:directory-read"
DIRECTORY_READ_GAP = 15
CARD_SIZE = (1200, 630)
# A failed video is made again by the member's status read (``read_may_retry``) at most this often, this many times.
READ_RETRY_GAP = timedelta(minutes=10)
READ_RETRIES = 3
# Why a request waits for an admin on this route; the member's words are ``wrapped.FAILURE_MESSAGES``.
NOT_TAGGED, AMBIGUOUS = "not_tagged", "name_ambiguous"
WAITING = (NOT_TAGGED, AMBIGUOUS)
# The longest name a photo match writes onto a person, so its deletion record can carry it exactly.
TAG_NAME_MAX = 80
# A deletion whose Wrapped another live request still shows is looked at again this often.
IN_USE_RECHECK = timedelta(hours=1)
# A deletion record keeps the name to clear this long; unconfirmed by then, the name is dropped from it.
NAME_KEPT_FOR = timedelta(days=30)
# How far media-intel's clock may run ahead of ours when a Wrapped made for a lost answer is looked for.
CLOCK_MARGIN = timedelta(minutes=2)
# A deletion record only an operator can settle: the worker never runs it again (``Parked``).
PARKED = datetime(9000, 1, 1, tzinfo=dt_timezone.utc)
# A record keeps the start of the workspace's ``mi.destination``: enough to tell a changed one.
DESTINATION_TAG = 16
# A ``WRAPPED_DELETE`` record's tail: what goes (a Wrapped id; ``made.<person>.<since>``, the person's one Wrapped
# made from ``since`` until the record was written; or ``name``, only the name), the destination, when it was
# written, and the name this request wrote on a person (``/<person id>/<name>``; ``/<person id>`` once dropped
# unconfirmed).
RECORD = re.compile(
    r"(?:(?P<wrapped_id>[0-9a-fA-F-]{36})|(?P<name_only>name)"
    r"|made\.(?P<made_by>[0-9a-fA-F-]{36})\.(?P<made_since>\d{1,12}))"
    r"(?:@(?P<destination>[0-9A-Za-z-]{1,16}))?~(?P<written>\d{1,12})"
    r"(?:/(?P<person>[0-9a-fA-F-]{36})(?:/(?P<name>.+))?)?", re.S)
Record = namedtuple("Record", "wrapped_id made_by made_since destination written clear dropped")


class _Later(Exception):
    """Another heavy call ran moments ago: try this step on a later read."""


def _heavy_turn():
    """Whether a ``create_wrapped`` or ``start_render`` may go now. An unreachable cache doesn't block them."""
    try:
        return bool(cache.add(HEAVY_KEY, 1, HEAVY_GAP))
    except Exception:
        return True


def is_people(row):
    return row is not None and row.maker == PEOPLE


def operator_linked(row):
    """Whether an operator linked this live people-route request to the member's tagged person."""
    return (is_people(row) and row.state != State.WITHDRAWN and isinstance(row.show, dict)
            and row.show.get("linked_by") == "operator" and _id(row.show.get("person_id")) is not None)


def _id(value):
    return value if isinstance(value, str) and UUID.fullmatch(value) else None


# ------------------------------------------------------------------ names

def normalise(name):
    """Fold case, accents, punctuation and spacing; drop honorifics. "Dr. Sam  Donegan" -> "sam donegan"."""
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    words = re.sub(r"[^\w]+", " ", text.replace("_", " ")).split()
    while words and words[0] in HONORIFICS:
        words = words[1:]
    return " ".join(words)


def member_names(user):
    """The names a member goes by here: their Chat profile name and their account name."""
    from .onboarding_models import CommunityMemberProfile

    profile = CommunityMemberProfile.objects.filter(user_id=user.pk).values_list(
        "first_name", "last_name").first() or ("", "")
    names = {" ".join(f"{first or ''} {last or ''}".split()) for first, last in (profile, (user.first_name,
                                                                                          user.last_name))}
    return sorted(name for name in names if name)


def directory(*, cached=False):
    """Who is tagged in media-intel, and their Wrapped cuts.

    ``{"names": {normalised name: [person ids]}, "labels": {person id: name}, "cuts": {person id: [cut, ...]}}``,
    each person's cuts newest first. A person counts once named in People; a cut's own name ("<name> - MLAI
    Wrapped <year>") is another name for its person. Raises ``ShowError``.

    ``cached`` takes the copy read in the last ``DIRECTORY_FOR`` seconds when there is one. Every read here
    keeps its answer for that long.
    """
    if cached:
        try:
            kept = cache.get(DIRECTORY_KEY)
        except Exception:
            kept = None
        if isinstance(kept, dict):
            return kept
    found = _read_directory()
    try:
        cache.set(DIRECTORY_KEY, found, DIRECTORY_FOR)
    except Exception:
        logger.warning("Wrapped: the People directory could not be kept for reuse")
    return found


def directory_for_a_read():
    """For a member's status read: the kept directory, else one read of People, else None.

    Only one read at a time asks media-intel while nothing is kept (``DIRECTORY_READ_GAP``): the others get
    None and look again on their next read. Raises ``ShowError``.
    """
    try:
        kept = cache.get(DIRECTORY_KEY)
    except Exception:
        kept = None
    if isinstance(kept, dict):
        return kept
    try:
        turn = bool(cache.add(DIRECTORY_READ_KEY, 1, DIRECTORY_READ_GAP))
    except Exception:
        turn = True
    return directory() if turn else None


def forget_directory():
    """After a cut is made here: the next lookup reads People again."""
    try:
        cache.delete(DIRECTORY_KEY)
    except Exception:
        pass


def _read_directory():
    people = mi.call("list_people", {}).get("people")
    made = mi.call("list_wrapped", {}).get("wrapped")
    if not isinstance(people, list) or not isinstance(made, list):
        raise mi.ShowError("unreadable", transient=True)
    names, labels, cuts = {}, {}, {}

    def add(label, person):
        key = normalise(label)
        if key:
            names.setdefault(key, set()).add(person)

    for entry in people:
        if not isinstance(entry, dict) or entry.get("fake") or entry.get("hidden"):
            continue
        person, name = _id(entry.get("person_id")), entry.get("name")
        if not person or not isinstance(name, str) or not name.strip() or UNKNOWN.match(name.strip()):
            continue
        if entry.get("named") is False:
            continue
        labels[person] = " ".join(name.split())
        add(name, person)
    for entry in made:
        if not isinstance(entry, dict) or entry.get("fake"):
            continue
        person, wrapped_id, cut_id = (_id(entry.get(key)) for key in ("person_id", "wrapped_id", "cut_id"))
        if not (person and wrapped_id and cut_id):
            continue
        cuts.setdefault(person, []).append({
            "wrapped_id": wrapped_id, "cut_id": cut_id, "created_at": entry.get("created_at"),
            "cut_name": entry.get("cut_name") if isinstance(entry.get("cut_name"), str) else "",
        })
        label = entry.get("person_name")
        if isinstance(label, str) and label.strip() and not UNKNOWN.match(label.strip()):
            labels.setdefault(person, " ".join(label.split()))
            add(label, person)
        found = CUT_NAME.match(entry.get("cut_name") or "")
        if found:
            add(found.group("name"), person)
    for person_cuts in cuts.values():
        person_cuts.sort(key=lambda cut: str(cut["created_at"] or ""), reverse=True)
    return {"names": {key: sorted(value) for key, value in names.items()}, "labels": labels, "cuts": cuts}


def match(names, people):
    """``("matched", person id)``, ``("none", [])`` or ``("ambiguous", [person ids])``. Never a guess."""
    found = set()
    for name in names:
        found.update(people["names"].get(normalise(name), ()))
    if len(found) == 1:
        return "matched", next(iter(found))
    return ("ambiguous", sorted(found)) if found else ("none", [])


# ------------------------------------------------------------------ start

def link_for(user, previous, people=None):
    """The person this member's Wrapped is made from, for ``wrapped.start``. Raises ``ShowError``.

    An operator's link on the member's earlier request for the year wins over a name match. ``people`` is a
    directory already read (``directory``); without it People is read now.
    """
    shown = (previous.show or {}) if is_people(previous) and previous.state != State.WITHDRAWN else {}
    people = people if people is not None else directory()
    if shown.get("linked_by") == "operator" and shown.get("person_id") in people["labels"]:
        person = shown["person_id"]
        return {"match": "matched", "person_id": person, "linked_by": "operator"}
    result, found = match(member_names(user), people)
    if result == "matched":
        return {"match": "matched", "person_id": found, "linked_by": "name"}
    return {"match": result, "candidates": found[:10]}


def find_by_photo(photo):
    """For a member nobody in People has the name of: their photo finds them. Returns a link for ``opened``.

    The photo goes only to media-intel's disposable Australian match (``wrapped_media_intel.match_once``, which
    requires the discard receipt). A single strong candidate is linked only while unnamed: the worker names them
    with the member's name (``_tag``). Raises ``WrappedError`` when the match can't be made.
    """
    from . import wrapped as core_module
    from . import wrapped_media_intel as shows

    query = shows.match_once(photo)
    try:
        result = mi.call("find_person_by_photo", {"query_id": query})
    except mi.ShowError:
        raise core_module.WrappedError(
            "private_match_unavailable", "We couldn’t complete the photo check. Try again later.", 503) from None
    state = result.get("state")
    if state == "photo_problem":
        problem = result.get("problem")
        return {"match": "photo", "code": "photo_unusable",
                "reason": problem if problem in shows.PHOTO_PROBLEMS else ""}
    if state == "no_match":
        return {"match": "photo", "code": "not_found_in_photos", "reason": "no_match"}
    if state == "weak_match":
        return {"match": "photo", "code": "weak_match", "reason": ""}
    candidates = result.get("candidates")
    if state != "matched" or not isinstance(candidates, list):
        raise core_module.WrappedError(
            "private_match_unavailable", "We couldn’t complete the photo check. Try again later.", 503)
    strong = [c for c in candidates if isinstance(c, dict) and c.get("band") == "strong" and _id(c.get("person_id"))]
    if len(strong) == 1 and strong[0].get("named") is False:
        return {"match": "matched", "person_id": strong[0]["person_id"], "linked_by": "photo", "tag_pending": True}
    # Named as someone else, or more than one strong candidate: an admin decides.
    return {"match": "ambiguous", "via": "photo",
            "candidates": sorted({c["person_id"] for c in strong})[:10]}


def opened(row, link, now):
    """Set a locked request from its link. A matched one is queued for the worker; the caller saves.

    A request linked again to the same person keeps the record of a name its photo match wrote on them, and of
    a Wrapped it made for them. One that now points elsewhere has the Wrapped its earlier link made here, and
    that name, deleted (``forget``).
    """
    from .wrapped_media_intel import PHOTO_PROBLEMS

    previous = row.show if isinstance(row.show, dict) and row.show.get("route") == ROUTE else {}
    kept = {}
    if previous and link.get("person_id") and previous.get("person_id") == link["person_id"]:
        written = _written_name(row, previous)
        if written:
            kept["tagged"] = written
        made, since = _made_here_id(previous), _making_since(previous)
        if made:
            kept["made_here_wrapped_id"] = made
        if since:
            kept["made_since"] = since.isoformat()
    elif previous:
        forget(row, "relinked")
    row.show = {"route": ROUTE, "destination": mi.destination(), "started_at": now.isoformat(), **link, **kept}
    row.show_id = None
    row.failure_code = row.failure_message = ""
    if link.get("match") == "matched":
        row.state, row.sync_after = State.QUEUED, now
    elif link.get("match") == "photo":
        # The existing "send another photo" states and words.
        row.state, row.sync_after = State.NEEDS_PHOTO, None
        row.failure_code = link["code"]
        row.failure_message = PHOTO_PROBLEMS.get(link.get("reason"), "")
    else:
        row.state, row.sync_after = State.NEEDS_ATTENTION, None
        row.failure_code = NOT_TAGGED if link.get("match") == "none" else AMBIGUOUS


def set_link(actor, request_id, person_id):
    """An operator's link from a member's request to a tagged person; starts a request that was waiting for it."""
    from . import wrapped as core

    if not _id(person_id) or not _id(str(request_id)):
        raise core._invalid("Give a request id and a person id.")
    people = directory()
    if person_id not in people["labels"]:
        raise core.WrappedError("unknown_person", "No named person with that id in media-intel's People.", 404)
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id).first()
        if row is None or row.state == State.WITHDRAWN or not is_people(row):
            raise core.WrappedError("not_found", "No live people-route Wrapped request with that id.", 404)
        if row.state not in (State.NEEDS_ATTENTION, State.NEEDS_PHOTO, State.FAILED):
            raise core._wrong_state(row.state)
        now = timezone.now()
        opened(row, {"match": "matched", "person_id": person_id, "linked_by": "operator"}, now)
        row.save()
        core._event(row, "person_linked", actor=actor, by="operator")
    advance(row.pk)
    return row


def read_may_retry(row, now):
    """Whether a status read may make a failed video again: one the maker failed (an operator's failure stays),
    at most ``READ_RETRIES`` times and once per ``READ_RETRY_GAP``. The count is kept in ``show``."""
    show = row.show if isinstance(row.show, dict) else {}
    if show.get("route") != ROUTE or show.get("operator_failed"):
        return False
    count = show.get("read_retries", 0)
    if type(count) is not int or count >= READ_RETRIES:
        return False
    last = show.get("read_retried_at")
    last = _when(last) if last else None
    return last is None or now - last >= READ_RETRY_GAP


def read_retries(row):
    """How many times status reads have already made this request's video again."""
    count = (row.show or {}).get("read_retries", 0) if isinstance(row.show, dict) else 0
    return count if type(count) is int else READ_RETRIES


# ------------------------------------------------------------------ worker

def _when(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _make_arguments(row, person, people):
    """``create_wrapped`` for a person with no cut, like the existing ones: a story with animated cards and made
    music, and the newest existing Wrapped's stat sheet and project."""
    name = " ".join(str(row.display_name or people["labels"].get(person) or "").split())[:80]
    arguments = {
        "person_id": person, "sequence": "story", "animated": True, "music": "made",
        "intro_line": f"MLAI Wrapped {row.year}", "cut_name": f"{name} - MLAI Wrapped {row.year}"[:160],
    }
    if name:
        arguments["intro_name"] = name
    newest = max((cut for cuts in people["cuts"].values() for cut in cuts),
                 key=lambda cut: str(cut["created_at"] or ""), default=None)
    if newest:
        options = (mi.call("get_wrapped", {"wrapped_id": newest["wrapped_id"]}).get("options") or {})
        for key in ("sheet_id", "project_id"):
            if _id(options.get(key)):
                arguments[key] = options[key]
    return arguments


def _find_cut(row, show, now):
    """Reuse the person's newest cut, else make one. Sets ``wrapped_id``, ``cut_id`` and ``made_here``."""
    person = show["person_id"]
    # The copy a status read just used will do to find a cut; a new cut is never made from a kept copy.
    people = directory(cached=True)
    cuts = people["cuts"].get(person) or []
    if not cuts:
        people = directory()
        cuts = people["cuts"].get(person) or []
    since = _making_since(show)
    if cuts:
        cut = cuts[0]
        made = _when(cut["created_at"])
        # A cut made after this request started making one was made by it, also when the answer was lost.
        show.update(wrapped_id=cut["wrapped_id"], cut_id=cut["cut_id"],
                    made_here=bool(cut["wrapped_id"] == show.get("made_here_wrapped_id")
                                   or (since and made and made >= since)))
    else:
        if not _heavy_turn():
            raise _Later
        arguments = _make_arguments(row, person, people)
        show["making"] = True
        try:
            answer = mi.call("create_wrapped", arguments)
        except mi.ShowError as error:
            if error.transient or "sheet_id" not in arguments:
                raise
            # The stat sheet may have no row for them: their footage numbers alone still make a Wrapped.
            arguments.pop("sheet_id")
            answer = mi.call("create_wrapped", arguments)
        wrapped_id, cut_id = _id(answer.get("wrapped_id")), _id(answer.get("cut_id"))
        if not (wrapped_id and cut_id):
            raise mi.ShowError("unreadable", transient=True)
        show.update(wrapped_id=wrapped_id, cut_id=cut_id, made_here=True)
        forget_directory()
    show.pop("making", None)
    show.pop("made_since", None)
    row.show_id = show["cut_id"]
    core()._event(row, "cut_chosen", made_here=show["made_here"])


def _tag(row, show):
    """Name the person a photo matched with the member's name, only while nobody has named them.

    Returns False when they were named as someone else meanwhile: the request then waits for an admin.
    """
    person = show["person_id"]
    people = directory()
    label = people["labels"].get(person)
    name = " ".join(str(row.display_name or "").split())[:TAG_NAME_MAX].strip()
    if label is not None:
        if not name or normalise(label) != normalise(name):
            return False
    else:
        from .wrapped_stats import FALLBACK_NAME

        if not name or name == FALLBACK_NAME:
            return False
        # Recorded first, so a write whose answer is lost is still undone when the Wrapped is deleted.
        show["tagged"] = {"person_id": person, "name": name}
        answer = mi.call("name_person", {"person_id": person, "name": name})
        if not isinstance(answer, dict):
            raise mi.ShowError("unreadable", transient=True)
        core()._event(row, "person_tagged", by="photo")
    show.pop("tag_pending", None)
    return True


def _cards_settled(show):
    """For a cut made here: swap in its animated cards and music as they become ready. True once done waiting."""
    view = mi.call("get_wrapped", {"wrapped_id": show["wrapped_id"]})
    if view.get("cut_id") not in (None, show["cut_id"]):
        raise mi.ShowError("unexpected_cut", transient=False)
    ready, rendering = view.get("cards_ready"), view.get("cards_rendering")
    music = (view.get("music") or {}).get("state") if isinstance(view.get("music"), dict) else None
    if (type(ready) is int and ready > 0) or music == "preparing":
        mi.call("place_wrapped_cards", {"wrapped_id": show["wrapped_id"]})
    waits = show.get("card_waits", 0)
    if waits < CARD_WAITS and ((type(ready) is int and ready > 0) or (type(rendering) is int and rendering > 0)
                               or music == "preparing"):
        show["card_waits"] = waits + 1
        return False
    show["cards_placed"] = True
    return True


def _render(row, show, now):
    """Start or follow the cut's full render. Returns True once a render of its current version is done."""
    cut = show["cut_id"]
    if not show.get("render_id"):
        if not _heavy_turn():
            raise _Later
        answer = mi.call("start_render", {"cut_id": cut, "preset": "full"})
        render = _id(answer.get("id"))
        if not render or answer.get("cut_id", cut) != cut:
            raise mi.ShowError("unreadable", transient=True)
        show["render_id"] = render
        core()._event(row, "render_started")
    answer = mi.call("get_render", {"cut_id": cut, "render_id": show["render_id"]})
    if answer.get("id", show["render_id"]) != show["render_id"] or answer.get("preset", "full") != "full":
        raise mi.ShowError("unexpected_render", transient=False)
    state = answer.get("state")
    row.state = State.MAKING
    if state == "failed":
        if show.get("render_retries", 0) >= 1:
            raise mi.ShowError("render_failed", transient=False)
        show["render_retries"] = show.get("render_retries", 0) + 1
        show.pop("render_id")
        return False
    if state == "done" and answer.get("is_current") is False and not show.get("rerendered"):
        # Made before the cut last changed: render its current version instead.
        show["rerendered"] = True
        show.pop("render_id")
        return False
    if state == "done":
        return True
    if state not in ("queued", "running"):
        raise mi.ShowError("unreadable", transient=True)
    progress = answer.get("progress_pct")
    show["progress"] = progress if type(progress) is int and 0 <= progress <= 100 else None
    return False


def _fail(row, code):
    logger.warning("Wrapped %s: the people route could not make the video (%s)", row.pk, code)
    previous = row.state
    row.state, row.failure_code, row.failure_message, row.sync_after = State.FAILED, "could_not_make", "", None
    core()._event(row, "maker_state", state=row.state, previous=previous, reason=code)


def _due(rows, now):
    return rows.filter(maker=PEOPLE, state__in=(State.QUEUED, State.MAKING), sync_after__lte=now)


def advance(request_id):
    """Take one request a step on: its cut, its cards, its render. Returns whether it was read."""
    now = timezone.now()
    deliver_now = False
    with transaction.atomic():
        row = _due(WrappedRequest.objects.select_for_update(skip_locked=True).filter(pk=request_id), now).first()
        if row is None:
            return False
        show = dict(row.show or {})
        if show.get("route") != ROUTE or show.get("match") != "matched" or not _id(show.get("person_id")):
            row.sync_after = None
            row.save(update_fields=["sync_after", "updated_at"])
            return False
        if show.get("destination") and show["destination"] != mi.destination():
            row.sync_after = now + RETRY
            row.save(update_fields=["sync_after", "updated_at"])
            return False
        row.sync_after = now + READ_EVERY
        try:
            if show.get("tag_pending") and not _tag(row, show):
                row.state, row.failure_code, row.sync_after = State.NEEDS_ATTENTION, AMBIGUOUS, None
                show.update(match="ambiguous", candidates=[show.pop("person_id")])
                # Named differently: whatever this request may have written is not there to clear.
                show.pop("tag_pending", None)
                show.pop("tagged", None)
                row.show = show
                row.save()
                core()._event(row, "maker_state", state=row.state, previous=State.QUEUED, reason="named_differently")
                return True
            if not show.get("cut_id"):
                _find_cut(row, show, now)
            if (not show.get("made_here") or show.get("cards_placed")
                    or _cards_settled(show)) and _render(row, show, now):
                row.sync_after, deliver_now = now + DELIVERY_LEASE, True
        except _Later:
            row.sync_after = now + timedelta(seconds=HEAVY_GAP)
        except mi.ShowError as error:
            if error.transient:
                row.sync_after = now + RETRY
            else:
                _fail(row, error.code)
        except (TypeError, ValueError, KeyError, AttributeError):
            logger.exception("Wrapped %s: media-intel's answer could not be read", row.pk)
            row.sync_after = now + RETRY
        row.show = show
        row.save()
    if deliver_now:
        deliver(request_id)
    return True


def deliver(request_id):
    """Check the finished render where media-intel keeps it, once, and make the request ready."""
    row = WrappedRequest.objects.filter(pk=request_id, maker=PEOPLE, state=State.MAKING,
                                        show_id__isnull=False).first()
    if row is None:
        return False
    show = row.show or {}
    cut, render = str(row.show_id), show.get("render_id")
    try:
        answer = mi.call("get_render", {"cut_id": cut, "render_id": render})
        if answer.get("state") != "done":
            WrappedRequest.objects.filter(pk=request_id, show_id=cut).update(sync_after=timezone.now())
            return False
        video = _checked_video(answer)
    except mi.ShowError as error:
        if error.transient:
            WrappedRequest.objects.filter(pk=request_id, show_id=cut).update(
                sync_after=timezone.now() + RETRY)
            return False
        return _undeliverable(request_id, cut, error.code)
    except Exception as error:
        logger.warning("Wrapped %s: checking the finished video failed (%s)", request_id, type(error).__name__)
        WrappedRequest.objects.filter(pk=request_id, show_id=cut).update(sync_after=timezone.now() + RETRY)
        return False
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id).first()
        if (row is None or row.state != State.MAKING or str(row.show_id) != cut
                or (row.show or {}).get("render_id") != render):
            return False
        row.video = video
        row.poster = {"source": MEDIA_INTEL, "content_type": "image/jpeg", "card": True,
                      "width": CARD_SIZE[0], "height": CARD_SIZE[1]}
        row.state, row.ready_at, row.sync_after = State.READY, timezone.now(), None
        row.failure_code = row.failure_message = ""
        row.save()
        core()._event(row, "video_ready", size_bytes=video["size_bytes"], maker=PEOPLE)
    logger.info("Wrapped %s: the person's Wrapped cut is ready", request_id)
    return True


def _checked_video(answer):
    """What the request keeps of a finished render: what it is and how big, never a link."""
    from . import wrapped as core_module

    size = answer.get("size_bytes")
    if type(size) is not int or not 0 < size <= core_module.MAX_VIDEO_BYTES:
        raise mi.ShowError("not_a_video", transient=False)
    head, served = mi.peek(_download(answer), 8)
    if served != size or head[4:8] != b"ftyp":
        raise mi.ShowError("not_a_video", transient=False)
    video = {"source": MEDIA_INTEL, "content_type": core_module.VIDEO_TYPE, "size_bytes": size}
    for key in ("width", "height"):
        if type(answer.get(key)) is int and 0 < answer[key] <= core_module.MAX_SIDE:
            video[key] = answer[key]
    return video


def _download(answer):
    download = answer.get("download")
    return mi.checked_link(download.get("url") if isinstance(download, dict) else None)


def _undeliverable(request_id, cut, code):
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(pk=request_id, show_id=cut).first()
        if row is None or row.state != State.MAKING:
            return False
        _fail(row, code)
        row.save()
    return False


def media_link(row, kind):
    """A fresh media-intel link to a ready request's video. Raises ``ShowError``.

    The poster is the share card, served here (``wrapped_public``), so it has no media-intel link. A render
    gone from media-intel fails the request, which then has no video to offer.
    """
    show = row.show or {}
    if kind != "video" or not is_people(row) or row.state != State.READY or not row.show_id:
        raise mi.ShowError("not_ready", transient=False)
    if show.get("destination") and show["destination"] != mi.destination():
        raise mi.ShowError("not_ready", transient=False)
    key = f"wrapped:cut-link:{row.pk}:{row.show_id}:{show.get('render_id')}"
    try:
        link = cache.get(key)
    except Exception:
        link = None
    if link:
        return link
    try:
        answer = mi.call("get_render", {"cut_id": str(row.show_id), "render_id": show.get("render_id")})
        if answer.get("state") != "done":
            raise mi.ShowError("not_ready", transient=True)
        link = _download(answer)
    except mi.ShowError as error:
        if error.code == "refused":
            _gone_after_ready(row.pk, row.show_id)
        else:
            logger.warning("Wrapped %s: media-intel gave no video link (%s)", row.pk, error.code)
        raise
    try:
        cache.set(key, link, LINK_REUSE)
    except Exception:
        logger.warning("Wrapped %s: a video link could not be kept for reuse", row.pk)
    return link


def _gone_after_ready(request_id, cut):
    with transaction.atomic():
        row = WrappedRequest.objects.select_for_update().filter(
            pk=request_id, show_id=cut, state=State.READY).first()
        if row is None:
            return
        core()._event(row, "render_gone")
        row.show_id, row.sync_after = None, None
        row.state, row.failure_code, row.failure_message = State.FAILED, "could_not_make", ""
        row.video = row.poster = row.share_code = row.shared_at = row.ready_at = None
        row.save()


# ------------------------------------------------------------------ deletion

class StillInUse(Exception):
    """Another live request shows this Wrapped, or is linked to the person whose name goes: it waits for that one."""


class Parked(Exception):
    """Nothing the worker can settle now: the record waits, shown as failed in the report, until ``until``."""

    def __init__(self, until):
        super().__init__(until)
        self.until = until


def _written_name(row, show):
    """``{"person_id", "name"}``: the name this request's photo match wrote onto its person, exactly, or None.

    Recorded by ``_tag``. A request tagged before that record existed is known by its ``person_tagged`` event
    since it was last opened, and its name is the one ``_tag`` wrote then.
    """
    tagged = show.get("tagged")
    if isinstance(tagged, dict):
        person, name = _id(tagged.get("person_id")), tagged.get("name")
        return {"person_id": person, "name": name} if person and isinstance(name, str) and name else None
    person = _id(show.get("person_id"))
    if not person or show.get("linked_by") != "photo" or show.get("tag_pending") or row._state.adding:
        return None
    started = _when(show.get("started_at"))
    events = WrappedEvent.objects.filter(request_id=row.pk, kind="person_tagged", detail__by="photo")
    if started:
        events = events.filter(created_at__gte=started)
    name = " ".join(str(row.display_name or "").split())[:200]
    return {"person_id": person, "name": name} if name and events.exists() else None


def _made_here_id(show):
    """The Wrapped this request made for its person, when it knows its id."""
    return _id(show.get("wrapped_id")) if show.get("made_here") else _id(show.get("made_here_wrapped_id"))


def _making_since(show):
    """Since when this request may have made its person's Wrapped without learning its id (a lost answer)."""
    if _id(show.get("wrapped_id")):
        return None
    if show.get("made_since"):
        return _when(show["made_since"])
    return _when(show.get("started_at")) if show.get("making") else None


def _seconds(when):
    return datetime.fromtimestamp(int(when), tz=dt_timezone.utc)


def _tail(record):
    if record.wrapped_id:
        what = record.wrapped_id
    elif record.made_by:
        what = f"made.{record.made_by}.{int(record.made_since.timestamp())}"
    else:
        what = "name"
    tail = what + (f"@{record.destination}" if record.destination else "") + f"~{int(record.written.timestamp())}"
    if record.clear:
        return tail + f"/{record.clear['person_id']}/{record.clear['name']}"
    return tail + (f"/{record.dropped}" if record.dropped else "")


def _record(tail):
    """The ``Record`` a ``WRAPPED_DELETE`` prefix's tail holds (``RECORD``). Raises ``ValueError``."""
    found = RECORD.fullmatch(tail)
    if not found:
        raise ValueError("Not a Wrapped deletion record")
    parts = found.groupdict()
    clear = {"person_id": parts["person"], "name": parts["name"]} if parts["name"] else None
    ids = [parts[key] for key in ("wrapped_id", "made_by", "person") if parts[key]]
    if not all(_id(value) for value in ids) or (parts["name_only"] and not parts["person"]):
        raise ValueError("Not a Wrapped deletion record")
    return Record(parts["wrapped_id"], parts["made_by"],
                  _seconds(parts["made_since"]) if parts["made_since"] else None, parts["destination"],
                  _seconds(parts["written"]), clear, None if clear else parts["person"])


def deletion(row, reason, now=None):
    """The ``WrappedCleanup`` prefix that deletes this request's Wrapped in media-intel, or None for none.

    On withdrawal or account deletion: the cut it shows, whichever way it was made. When the request is linked
    to someone else instead (``relinked``), only a cut made here: one found already made belongs to that person.
    A Wrapped it started making without learning its id is looked for by its person and time (``made.``).
    With any of these, or alone, the name its photo match wrote onto the person, for ``delete_wrapped`` to
    clear if unchanged.
    """
    show = row.show if isinstance(row.show, dict) else {}
    if not is_people(row) or show.get("route") != ROUTE:
        return None
    made = _made_here_id(show)
    wrapped_id = made if reason == "relinked" else (_id(show.get("wrapped_id")) or made)
    since, person = (None if wrapped_id else _making_since(show)), _id(show.get("person_id"))
    made_by = person if since and person else None
    written = _written_name(row, show)
    if not (wrapped_id or made_by or written):
        return None
    destination = show.get("destination")
    destination = (destination[:DESTINATION_TAG] if isinstance(destination, str)
                   and re.fullmatch(r"[0-9A-Za-z-]+", destination) else None)
    record = Record(wrapped_id, made_by, since if made_by else None, destination, now or timezone.now(), written,
                    None)
    if written and len(WRAPPED_DELETE + _tail(record)) > WrappedCleanup._meta.get_field("prefix").max_length:
        logger.warning("Wrapped %s: the name written on its person is too long to record for clearing", row.pk)
        record = record._replace(clear=None)
        if not (wrapped_id or made_by):
            return None
    return WRAPPED_DELETE + _tail(record)


def forget(row, reason):
    """Schedule the deletion of this request's Wrapped in media-intel (``deletion``), run once the caller commits.

    Returns the prefix scheduled, or None.
    """
    prefix = deletion(row, reason)
    if prefix is None:
        return None
    core()._schedule(prefix)
    show = row.show or {}
    record = _record(prefix[len(WRAPPED_DELETE):])
    core()._event(row, "wrapped_to_delete", wrapped_id=record.wrapped_id,
                  cut_id=show.get("cut_id") if record.wrapped_id == show.get("wrapped_id") else None,
                  made_here=bool(record.made_by or (record.wrapped_id and record.wrapped_id == _made_here_id(show))),
                  clears_name=bool(record.clear), reason=reason)
    transaction.on_commit(lambda: core().purge(prefix), robust=True)
    return prefix


def _shown(wrapped_id):
    """Whether a live request shows this Wrapped."""
    return WrappedRequest.objects.filter(maker=PEOPLE, show__wrapped_id=wrapped_id).exclude(
        state=State.WITHDRAWN).exists()


def _linked(person):
    """Whether a live request is linked to this person."""
    return WrappedRequest.objects.filter(maker=PEOPLE, show__person_id=person).exclude(
        state=State.WITHDRAWN).exists()


def _list_wrapped():
    made = mi.call("list_wrapped", {}).get("wrapped")
    if not isinstance(made, list):
        raise mi.ShowError("unreadable", transient=True)
    return made


def _made_after(record, made):
    """The Wrapped ids in ``made`` (``list_wrapped``) made for the record's person from ``made_since`` until it
    was written."""
    found = set()
    for entry in made:
        if not isinstance(entry, dict) or entry.get("fake") or _id(entry.get("person_id")) != record.made_by:
            continue
        created = _when(entry.get("created_at"))
        if _id(entry.get("wrapped_id")) and created and record.made_since <= created < record.written + CLOCK_MARGIN:
            found.add(entry["wrapped_id"])
    return found


def _resolved(record, made=None):
    """``(Wrapped id or None, whether it waits for another live request)`` for a record. Raises ``Parked`` when
    more than one Wrapped could be a ``made.`` record's; ``made`` is ``list_wrapped``, read when needed."""
    wrapped_id = record.wrapped_id
    if record.made_by:
        found = _made_after(record, _list_wrapped() if made is None else made)
        if len(found) > 1:
            # Not one this request surely made: an operator decides, the name kept no longer than allowed.
            raise Parked(record.written + NAME_KEPT_FOR if record.clear else PARKED)
        wrapped_id = next(iter(found), None)
    if wrapped_id:
        return wrapped_id, _shown(wrapped_id)
    return None, bool(record.clear) and _linked(record.clear["person_id"])


def delete_wrapped(target):
    """Delete one Wrapped in media-intel, and clear the name its request wrote, from a ``WRAPPED_DELETE`` tail.

    Done only on media-intel's receipt; ``already_gone`` counts. Raises ``StillInUse`` while another live
    request shows it (or, for a name alone, is linked to that person), ``Parked`` when only an operator can
    settle it, and ``ShowError`` or ``ValueError`` when it must be retried.
    """
    record = _record(target)
    if record.destination and record.destination != mi.destination()[:DESTINATION_TAG]:
        raise mi.ShowError("cleanup_destination_changed", transient=True)
    wrapped_id, in_use = _resolved(record)
    if not (wrapped_id or record.clear):
        if record.made_by:
            return
        raise Parked(PARKED)
    if in_use:
        raise StillInUse
    arguments = {"wrapped_id": wrapped_id} if wrapped_id else {}
    if record.clear:
        arguments["clear_name"] = record.clear
    receipt = mi.call("delete_wrapped", arguments)
    if receipt.get("deleted") is not True or receipt.get("wrapped_id") != wrapped_id:
        raise mi.ShowError("unconfirmed_deletion", transient=True)
    forget_directory()
    logger.info("Wrapped %s deleted in media-intel: already gone %s, cut %s, %s renders queued, %s assets, "
                "name cleared %s (%s)", wrapped_id, receipt.get("already_gone"), receipt.get("cut_deleted"),
                receipt.get("renders_queued_for_removal"), receipt.get("assets_removed"),
                receipt.get("name_cleared"), receipt.get("name_kept_reason"))


def purge_deletion(prefix):
    """For ``wrapped.purge``: run one scheduled ``WRAPPED_DELETE``; its record goes once media-intel confirms.

    A name still unconfirmed ``NAME_KEPT_FOR`` after the record was written is dropped from it: the Wrapped's
    deletion goes on without it, and the record then stays parked as a name alone with only the person's id, for
    an operator (``deletions``). Returns False when the record must be retried.
    """
    now = timezone.now()
    records = WrappedCleanup.objects.filter(prefix=prefix)
    try:
        record = _record(prefix[len(WRAPPED_DELETE):])
        if record.clear and now >= record.written + NAME_KEPT_FOR:
            logger.warning("Wrapped deletion %s: media-intel never confirmed the name's clearing; it is dropped",
                           prefix.partition("/")[2].partition("/")[0])
            record = record._replace(clear=None, dropped=record.clear["person_id"])
            prefix = WRAPPED_DELETE + _tail(record)
            records.update(prefix=prefix)
            records = WrappedCleanup.objects.filter(prefix=prefix)
        delete_wrapped(prefix[len(WRAPPED_DELETE):])
    except StillInUse:
        records.update(due=now + IN_USE_RECHECK)
        return False
    except Parked as parked:
        records.update(due=parked.until)
        return False
    except Exception:
        # The record may carry a name: only what goes is logged.
        logger.warning("Wrapped cleanup of %s will be retried", prefix.partition("/")[2].partition("/")[0],
                       exc_info=True)
        records.update(due=now + timedelta(minutes=5))
        return False
    if record.dropped:
        records.update(prefix=WRAPPED_DELETE + _tail(Record(None, None, None, record.destination, record.written,
                                                            None, record.dropped)), due=PARKED)
        return True
    # What media-intel confirmed deleted is gone for good: its record never runs again.
    records.delete()
    return True


def deletions(now=None):
    """Every people-route Wrapped (or name alone) still to be deleted in media-intel, for the report.

    ``kind`` is ``wrapped``, ``made_after`` (a Wrapped started for a lost answer, found by person and time) or
    ``name``. ``state`` is ``pending`` (due now), ``failed`` (media-intel didn't confirm the last try and the
    worker retries at ``due``; or only an operator can settle it; or the name was dropped unconfirmed,
    ``name_not_cleared``, with the ``person_id`` still carrying it) or ``in_use`` (another live request still
    shows the Wrapped the worker would delete, or, for a name alone, is linked to that person). When media-intel
    can't list its Wrapped, a ``made_after`` record's state comes from ``due`` alone and ``in_use_unknown`` is set.
    """
    now = now or timezone.now()
    found, made, unread = [], None, False
    for prefix, due in WrappedCleanup.objects.filter(prefix__startswith=WRAPPED_DELETE).order_by("due").values_list(
            "prefix", "due"):
        try:
            record = _record(prefix[len(WRAPPED_DELETE):])
        except ValueError:
            found.append({"record": prefix[:80], "state": "unreadable", "due": due})
            continue
        if record.made_by and made is None and not unread:
            try:
                made = _list_wrapped()
            except mi.ShowError:
                logger.warning("Wrapped report: media-intel's Wrapped could not be listed")
                unread = True
        unknown = bool(record.made_by and unread)
        try:
            in_use = not unknown and _resolved(record, made)[1]
        except Parked:
            in_use = False
        state = ("failed" if record.dropped else "in_use" if in_use else "pending" if due <= now else "failed")
        entry = {"wrapped_id": record.wrapped_id,
                 "kind": "wrapped" if record.wrapped_id else "made_after" if record.made_by else "name",
                 "clears_name": bool(record.clear), "name_not_cleared": bool(record.dropped),
                 "person_id": record.dropped, "written": record.written, "due": due, "state": state}
        if unknown:
            entry["in_use_unknown"] = True
        found.append(entry)
    return found


def legacy_cuts_to_delete():
    """Cuts made here for a request withdrawn before deletions were scheduled (a ``cut_to_delete`` event and no
    deletion since), and no live request uses. Listed only: an operator deletes them in media-intel's editor."""
    wanted = {}
    for detail in WrappedEvent.objects.filter(kind="cut_to_delete").values_list("detail", flat=True):
        if isinstance(detail, dict) and _id(detail.get("cut_id")):
            wanted[detail["cut_id"]] = detail
    scheduled = {detail.get("wrapped_id") for detail in WrappedEvent.objects.filter(
        kind="wrapped_to_delete").values_list("detail", flat=True) if isinstance(detail, dict)} - {None}
    in_use = {str(cut) for cut in WrappedRequest.objects.filter(maker=PEOPLE, show_id__isnull=False).exclude(
        state=State.WITHDRAWN).values_list("show_id", flat=True)}
    return [detail for cut, detail in wanted.items() if cut not in in_use and detail.get("wrapped_id") not in scheduled]


def tick():
    now = timezone.now()
    due = list(_due(WrappedRequest.objects.all(), now).order_by("sync_after").values_list("pk", flat=True)[:PER_TICK])
    done = 0
    for pk in due:
        try:
            done += advance(pk)
        except Exception:
            logger.exception("Wrapped %s: the people route's step failed", pk)
            WrappedRequest.objects.filter(pk=pk).update(sync_after=timezone.now() + RETRY)
    return {"cuts_read": done}


def worker_status():
    rows = WrappedRequest.objects.filter(maker=PEOPLE)
    return {
        "people_waiting_for_a_person": rows.filter(state=State.NEEDS_ATTENTION, failure_code__in=WAITING).count(),
        "people_in_progress": rows.filter(state__in=(State.QUEUED, State.MAKING)).count(),
        "people_due": _due(rows, timezone.now()).count(),
        "wrapped_to_delete": WrappedCleanup.objects.filter(prefix__startswith=WRAPPED_DELETE).count(),
    }


def member_view(row):
    """The progress label for ``wrapped.status``."""
    show = row.show or {}
    if row.state == State.MAKING and type(show.get("progress")) is int:
        return f"Making your video… {show['progress']}%"
    return None


def core():
    from . import wrapped

    return wrapped
