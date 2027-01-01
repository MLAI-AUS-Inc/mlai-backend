"""The MLAI event defaults. Preview and creation share this exact contract."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils.crypto import salted_hmac

from roo.event_ticket_policy import EVENT_TICKET_MAX_CENTS_EXCLUSIVE
from .luma_event_art import valid_image_url

UTC = timezone.utc
CALENDAR = "Australian AI Events Calendar"
CONSENT = "Can MLAI email you about future event invitations and community news?"
QUESTIONS = [
    {"id": "mlai-age", "label": "Will you be under 18 on the event date?",
     "question_type": "select", "options": ["Yes", "No"], "multiple": False, "required": True},
    {"id": "mlai-diet", "label": "Do you have any dietary requirements?",
     "question_type": "select", "multiple": True, "required": True,
     "options": ["None", "Vegetarian", "Vegan", "Gluten-free", "Dairy-free", "Halal",
                 "Other (please contact the organisers)"]},
    {"id": "mlai-news", "label": CONSENT, "question_type": "agree-check", "required": False},
]
PERKS = (
    "**Volunteered with MLAI? Use your Roo Points for a half-price or free ticket.**\n\n"
    "Before booking, open [MLAI Chat](https://chat.mlai.au/) and find this event under "
    "**Upcoming events**. Choose **Member perks** to see the eligible ticket and points cost. "
    "After redeeming, select **Open discounted booking** to finish registering on Luma. "
    "Points are spent when your code is issued. Organiser approval still applies."
)
COPY_LIMITS = {"name": 110, "summary": 500, "speaker": 180, "agenda": 420, "venue": 240}
TIME_FIELDS = {"start_at", "end_at", "cutoff"}
MEDIA = {"cover_url", "banner_url"}
PRICES = {"standard_cents", "early_cents", "late_cents"}
COUNTS = {"early_count", "standard_count", "late_count"}
OPTIONAL = {"timezone", "free", "meeting_url", "capacity"}
REQUIRED = {"name": "title", "summary": "a sentence about the event", "start_at": "start date and time",
            "end_at": "finish time", "capacity": "venue capacity"}


class BriefError(ValueError):
    """Static prompts that are safe to show the organiser."""


def clean_fields(fields):
    if not isinstance(fields, dict) or set(fields).difference(
        COPY_LIMITS, TIME_FIELDS, MEDIA, PRICES, COUNTS, OPTIONAL
    ):
        raise BriefError("Send the event details only. Roo chooses the calendar and registration rules.")
    clean = {}
    for key, value in fields.items():
        if key in PRICES | COUNTS | {"capacity"}:
            minimum = 0 if key in {"early_count", "late_count"} else 1
            if type(value) is not int or not minimum <= value <= 1_000_000:
                raise BriefError(f"Check {key.replace('_', ' ')}. Use whole counts and prices in AUD cents.")
        elif key == "free":
            if type(value) is not bool:
                raise BriefError("Is this event free or paid?")
        else:
            if not isinstance(value, str) or len(value) > COPY_LIMITS.get(key, 1024):
                raise BriefError(f"Please shorten or correct the {key.replace('_', ' ')}.")
            value = " ".join(value.split())
            if not value or re.search(r"[<>\x00-\x1f\u202a-\u202e\u2066-\u2069]", value):
                raise BriefError(f"Please provide a plain-text {key.replace('_', ' ')}.")
            if key in COPY_LIMITS and re.search(r"(?:https?:|www\.|@|[\[\]`*\\])", value, re.I):
                raise BriefError("Use plain event copy without links, mentions or markup. Send joining links separately.")
            if key in MEDIA and not valid_image_url(value):
                raise BriefError("Use an original images.lumacdn.com image URL, or omit artwork for a matching generated set.")
            if key == "meeting_url":
                try:
                    url = urlsplit(value)
                    valid = (url.scheme == "https" and url.hostname and "." in url.hostname
                             and url.port in (None, 443) and url.username is None)
                except ValueError:
                    valid = False
                if not valid or re.search(r"[\s\\]", value):
                    raise BriefError("Send a valid HTTPS meeting link.")
        clean[key] = value
    return clean


def merge_details(previous, changes):
    """Do not accidentally retain an old location, price schedule or mismatched art."""
    changes = clean_fields(changes)
    details = previous.copy()
    if "venue" in changes or "meeting_url" in changes:
        details.pop("meeting_url", None)
        details.pop("venue", None)
    if "cover_url" in changes:
        details.pop("banner_url", None)
    if changes.get("free"):
        for k in PRICES | COUNTS | {"cutoff"}:
            details.pop(k, None)
    if changes.keys() & PRICES:
        details.pop("free", None)
    for tier in ("early", "late"):
        if changes.get(f"{tier}_count") == 0:
            details.pop(f"{tier}_cents", None)
    if changes.get("late_count") == 0:
        details.pop("cutoff", None)
    return {**details, **changes}


def missing(details):
    needs = [label for key, label in REQUIRED.items() if key not in details]
    venue = details.get("venue", "")
    if not details.get("meeting_url") and (
        not venue or re.search(r"\b(?:tbc|tbd|unconfirmed|tentative|to be (?:confirmed|decided))\b", venue, re.I)
    ):
        needs.append("confirmed venue and address or an online meeting link")
    return needs


def local_time(raw, zone):
    if re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::00)?(?:Z|[+-]\d\d:\d\d)?", raw):
        try:
            value = datetime.fromisoformat(raw)
            wall = value.replace(tzinfo=None)
            possible = set()
            for fold in (0, 1):
                candidate = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
                if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                    possible.add(candidate)
            if value.tzinfo and value.astimezone(UTC) in possible:
                return value.astimezone(zone)
            if value.tzinfo is None and len(possible) == 1:
                return possible.pop().astimezone(zone)
        except (OverflowError, ValueError):
            pass
    raise BriefError("Check the local date and time. For a daylight saving change, include the correct UTC offset.")


def stamp(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def display(dt):
    return dt.strftime("%a %-d %b %Y, %-I:%M %p %Z")


def ticket_plan(details, start, now):
    cap = details["capacity"]
    base = {"type": "paid", "is_hidden": False, "is_flexible": False, "require_approval": True}
    if details.get("free"):
        if details.keys() & (PRICES | COUNTS | {"cutoff"}):
            raise BriefError("Choose either free entry or a paid ticket plan.")
        return [{**base, "type": "free", "name": "Standard", "max_capacity": cap}], None
    start_utc = start.astimezone(UTC)
    cutoff = (local_time(details["cutoff"], start.tzinfo).astimezone(UTC)
              if "cutoff" in details else start_utc - timedelta(hours=48))
    timed = now < cutoff < start_utc
    if not timed and ("cutoff" in details or details.get("late_count") or "late_cents" in details):
        raise BriefError("Choose a future Late Bird opening time before the event, or remove Late Bird.")
    early = details.get("early_count", min(10, cap - 1) if timed else 0)
    standard = details.get("standard_count", cap - early)
    late = details.get("late_count", min(50, cap) if timed else 0)
    if not 1 <= standard <= cap or early > cap or late > cap:
        raise BriefError("Check the allocations. Each tier must fit the event cap and leave a Standard ticket.")
    if ("cutoff" in details and not late) or ("early_cents" in details and not early) or (
        "late_cents" in details and not late
    ):
        raise BriefError("Check the tier prices and sale times against the ticket counts.")
    price = details.get("standard_cents", 2460)
    early_price = details.get("early_cents", 1460)
    late_price = details.get("late_cents", 3460)
    if (early and early_price >= price) or (late and late_price <= price):
        raise BriefError("Early Bird must cost less than Standard and Late Bird more. For one price, remove both bird tiers.")
    paid = {**base, "currency": "aud"}
    tiers = [{**paid, "name": "Standard", "cents": price, "max_capacity": standard}]
    if early:
        tiers.append({**paid, "name": "Early Bird", "cents": early_price, "max_capacity": early})
    if late:
        for tier in tiers:
            tier["valid_end_at"] = stamp(cutoff)
        tiers.append({**paid, "name": "Late Bird", "cents": late_price,
                      "max_capacity": late, "valid_start_at": stamp(cutoff)})
    return tiers, cutoff.astimezone(start.tzinfo) if late else None


def _address_words(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    words = re.findall(r"\w+", normalized)
    abbreviations = {"street": "st", "road": "rd", "avenue": "ave", "lane": "ln", "drive": "dr"}
    return " ".join(abbreviations.get(word, word) for word in words)


def _protect_location(details):
    public = " ".join(details.get(k, "") for k in ("name", "summary", "speaker", "agenda"))
    if "meeting_url" in details:
        host = urlsplit(details["meeting_url"]).hostname
        if host.removeprefix("www.") in public.casefold():
            raise BriefError("Keep meeting details out of the title and public event copy.")
    else:
        venue = details["venue"]
        # Catch the venue and a repeated street segment even when the model
        # drops the suburb or expands an abbreviation in the public summary.
        parts = [venue, *(p for p in venue.split(",") if re.search(r"\d", p))]
        text = " " + _address_words(public) + " "
        for part in parts:
            phrase = _address_words(part)
            street = re.search(r"\b\d+\w* (?:\w+ ){1,5}(?:st|rd|ave|ln|dr)\b", phrase)
            if ((len(phrase) >= 5 and " " + phrase + " " in text)
                    or (street and " " + street.group() + " " in text)):
                raise BriefError("Remove the precise venue from the title and public copy. Keep it in the venue field.")


def build(details, now, perks_enabled):
    _protect_location(details)
    zone_name = details.get("timezone", "Australia/Melbourne")
    try:
        if not zone_name.startswith("Australia/"):
            raise ValueError
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        raise BriefError("Which Australian city or time zone should I use?") from None
    start, end = (local_time(details[k], zone) for k in ("start_at", "end_at"))
    if not now < start.astimezone(UTC) < end.astimezone(UTC):
        raise BriefError("Choose a future start and an end time after it.")
    if "venue" in details and "meeting_url" in details:
        raise BriefError("Choose one physical venue or one online meeting link for this listing.")
    if "banner_url" in details and "cover_url" not in details:
        raise BriefError("Supply the original cover alongside the banner so the two can be checked together.")
    tickets, cutoff = ticket_plan(details, start, now)
    paid = tickets[0]["type"] == "paid"
    perks = paid and perks_enabled and all(t["cents"] < EVENT_TICKET_MAX_CENTS_EXCLUSIVE for t in tickets)
    time_line = (start.strftime("%A %-d %B %Y · %-I:%M %p") + " – " + end.strftime("%-I:%M %p %Z")
                 if start.date() == end.date() and start.utcoffset() == end.utcoffset()
                 else display(start) + " to " + display(end))
    ticket_lines = []
    for tier in tickets:
        price = f"A${tier['cents'] / 100:.2f}" if paid else "Free"
        timing = ""
        if cutoff:
            timing = (" from " if tier.get("valid_start_at") else " until ") + display(cutoff)
        ticket_lines.append(f"{tier['name']} · {price} · up to {tier['max_capacity']}{timing}")
    sections = [details["summary"]]
    if perks:
        sections.append(PERKS)
    if details.get("speaker"):
        sections.append("**Speaker**\n\n" + details["speaker"])
    if details.get("agenda"):
        sections.append("**Running order**\n\n" + details["agenda"])
    sections += [
        "**" + time_line + "**", "**Tickets**\n\n" + "\n\n".join(ticket_lines),
        f"Total capacity across all ticket types is {details['capacity']}. One ticket per person. "
        "All registrations need organiser approval. Details will be shared with approved guests.",
        "Hosted by [MLAI](https://mlai.au).",
    ]
    title_key = unicodedata.normalize("NFKC", details["name"]).casefold()
    identity = " ".join(title_key.split()) + "|" + stamp(start)
    slug = "mlai-" + salted_hmac("luma-event", identity, algorithm="sha256").hexdigest()[:18]
    location = ({"meeting_url": details["meeting_url"]} if "meeting_url" in details else
                {"geo_address_json": {"type": "manual", "address": details["venue"]}})
    payload = {
        "name": details["name"], "slug": slug, "start_at": stamp(start), "end_at": stamp(end),
        "timezone": zone_name, **location, "description_md": "\n\n".join(sections),
        "visibility": "private", "registration_open": False, "location_visibility": "guests-only",
        "max_capacity": details["capacity"], "show_guest_list": False, "waitlist_status": "disabled",
        "can_register_for_multiple_tickets": False, "registration_questions": QUESTIONS,
        "ticket_types": tickets, "reminders_disabled": False, "feedback_email": {"enabled": True},
        "pending_approval_email_md": "Thanks for registering with MLAI. Your request is awaiting organiser approval. Please wait for confirmation before attending.",
        "confirmation_email_md": "Your registration is approved. Check this invitation for access details. If you can no longer attend, please cancel your ticket so someone else can join.",
    }
    art = ("Cover and banner supplied" if details.get("banner_url") else
           "Matching banner from supplied cover" if details.get("cover_url") else
           "Generate a matching square cover and animated banner")
    location_label = details.get("venue") or details["meeting_url"]
    preview = [
        f"*Preview · {CALENDAR}*\n{details['name']}\nApproved guests only · {location_label}",
        f"{art} on creation. " + " ".join(details[k] for k in ("cover_url", "banner_url") if k in details),
        payload["description_md"].replace("**", "*"),
        "Guest list hidden. Precise location for approved guests only. Waitlist off. "
        "Pending and confirmation emails, reminders and standard feedback on.",
        "Registration questions\n" + "\n".join(
            f"• {q['label']} ({'required' if q['required'] else 'optional, unchecked'})" for q in QUESTIONS
        ),
    ]
    if paid and not perks:
        preview.append("Roo Points omitted. Check Member perks eligibility before advertising a discount.")
    return payload, "\n\n".join(preview), start
