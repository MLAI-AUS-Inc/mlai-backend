"""Build, approve and reconcile private Roo event requests on a shared cache."""
from __future__ import annotations

import logging
import secrets
from datetime import datetime

from django.core.cache import cache
from django.utils import timezone

from roo.event_discounts import account_perks_enabled
from roo.event_ticket_policy import auto_perks_mode
from .luma_event_art import prepare_art
from .luma_event_playbook import PERKS, BriefError, build, merge_details, missing
from .luma_event_writer import LumaWriter, WriterError

logger = logging.getLogger(__name__)
PREVIEW_TTL = 30 * 60
REVIEW_TTL = 24 * 3600
PREFIX = "roo:luma-setup:v1:"
EDIT = "Reply with “Event details …” and the changes in this DM."
EXPIRED = "That review expired, changed or belongs to another DM. Check Luma for an existing draft before starting again."


class ReviewError(ValueError):
    """The requested transition could not be proven safe."""


def _perks_enabled():
    return account_perks_enabled() and auto_perks_mode() == "on"


def _plan(details):
    return build(details, timezone.now(), _perks_enabled())


def _check_other_events(writer, payload):
    if writer.find_duplicate(payload):
        raise ReviewError("An event with that name and start time already exists on Australian AI. Check it in Luma.")


def _preview(scope, fields, source):
    if not isinstance(fields, dict):
        raise BriefError("Please send the event details.")
    fields = fields.copy()
    follow = fields.pop("continue_draft", False)
    if type(follow) is not bool:
        raise BriefError("Start a new event or reply with “Event details …” to revise the current preview.")
    previous = cache.get(scope) if follow else None
    if follow and previous is None:
        raise ReviewError("I couldn't find a recent preview in this DM. Please resend the complete event details.")
    if previous and previous.get("token") and cache.get(scope + ":draft:" + previous["token"]):
        raise ReviewError("A Luma draft already exists. Review it in Luma before making changes.")
    try:
        details = merge_details(previous["details"] if follow else {}, fields)
    except BriefError:
        # Never leave a confirmation valid after an unsuccessful correction.
        if previous:
            cache.set(scope, {"details": previous["details"], "source": source}, PREVIEW_TTL)
        else:
            cache.delete(scope)
        raise
    # A changed brief supersedes the prior command even if it needs more work.
    record = {"details": details, "source": source}
    cache.set(scope, record, PREVIEW_TTL)
    needs = missing(details)
    if needs:
        return "To prepare the event, please send " + ", ".join(needs) + ". " + EDIT
    payload, preview, _ = _plan(details)
    writer = LumaWriter()
    writer.verify_calendar()
    _check_other_events(writer, payload)
    if cache.get(scope) != record:
        raise ReviewError("Another event preview is newer. Please use the latest preview.")
    token = secrets.token_hex(8)
    cache.set(scope, dict(record, token=token, payload=payload), PREVIEW_TTL)
    return (preview + "\n\nCheck the venue allows this headcount and ticket price. " + EDIT
            + "\nTo create an unlisted draft with registration closed, reply within 30 minutes with just\n"
            + f"create event {token}")


def _link(payload):
    return "https://luma.com/" + payload["slug"]


def _check_saved(writer, record, published):
    payload = record["payload"]
    link = _link(payload)
    try:
        fields = writer.verify(record["id"], payload, published=published)
    except WriterError:
        fields = ["Luma readback"]
    if fields:
        state = "Publication could not be verified" if published else "Publication blocked"
        raise ReviewError(
            f"{state}. Check the existing listing in Luma ({', '.join(fields)}). "
            f"Do not create a second event. {_manage(record)}"
        )
    if published:
        return f"Verified on the Australian AI Events Calendar. Registration is open with approval required. {link}"
    return (f"Verified the unlisted draft with registration closed. {link}\n"
            "Check the cover and GIF on mobile and desktop. Confirm venue access, check-in staff, "
            "dietaries and under-18 arrangements with the committee. "
            f"Add a host in Luma for registration notifications. {_manage(record)}\n"
            "To make this listing public and open registration, reply in this DM within 24 hours with just\n"
            f"publish event {record['publish_token']}")


def _manage(record):
    return "https://luma.com/event/manage/" + record["id"]


def _create(scope, token, source):
    receipt_key = scope + ":draft:" + token
    saved = cache.get(receipt_key)
    if saved:
        # A lost reply can only re-read its original result.
        publishing = bool(cache.get(receipt_key + ":attempted"))
        result = _check_saved(LumaWriter(), saved, publishing)
        if not publishing:
            cache.set(scope + ":publish:" + saved["publish_token"], receipt_key, REVIEW_TTL)
        return result
    review = cache.get(scope)
    if not review or review.get("token") != token or review["source"] == source:
        raise ReviewError(EXPIRED)
    details = review["details"]
    payload, _, start = _plan(details)
    if payload != review["payload"]:
        raise ReviewError("Ticket timing or the playbook changed. Request a fresh event preview.")
    writer = LumaWriter()
    writer.verify_calendar()
    _check_other_events(writer, payload)
    if not cache.add(receipt_key + ":preparing", True, PREVIEW_TTL):
        raise ReviewError("This request is already being processed. Check Luma before requesting another draft.")
    cover, banner = prepare_art(
        name=payload["name"], start=start, cover_url=details.get("cover_url", ""),
        banner_url=details.get("banner_url", ""),
    )
    if cache.get(scope) != review:
        raise ReviewError(EXPIRED)
    payload["cover_url"] = cover
    alt = "MLAI event banner" if details.get("banner_url") else start.strftime("MLAI · %-d %B %Y · %-I:%M %p %Z")
    payload["description_md"] = f"![{alt}]({banner})\n\n" + payload["description_md"]
    # The credential-scoped provider slug also prevents a duplicate if Redis
    # loses this short-lived inter-organiser exclusion or a create response.
    if not cache.add(PREFIX + "attempt:" + payload["slug"], True, PREVIEW_TTL):
        raise ReviewError("A matching create was already attempted. Check the calendar before retrying.")
    try:
        event_id = writer.create(payload)
    except WriterError:
        logger.warning("Luma draft outcome unknown for %s", payload["slug"])
        raise ReviewError("Luma didn't confirm creation. Check the calendar and its payment setup before retrying. "
                          "A draft may already exist at " + _link(payload)) from None
    publish_token = secrets.token_hex(8)
    saved = dict(id=event_id, payload=payload, publish_token=publish_token, source=source)
    cache.set(receipt_key, saved, REVIEW_TTL)
    logger.info("Luma returned draft %s", event_id)
    result = _check_saved(writer, saved, False)
    cache.set(scope + ":publish:" + publish_token, receipt_key, REVIEW_TTL)
    return result


def _publish(scope, token, source):
    key = cache.get(scope + ":publish:" + token)
    saved = cache.get(key) if key else None
    if not saved or saved["publish_token"] != token or saved["source"] == source:
        raise ReviewError(EXPIRED)
    writer = LumaWriter()
    writer.verify_calendar()
    if cache.get(key + ":attempted"):
        return _check_saved(writer, saved, True)
    payload = saved["payload"]
    now = timezone.now()
    if datetime.fromisoformat(payload["start_at"]) <= now:
        raise ReviewError("The event has already started. Publication blocked.")
    cutoff = payload["ticket_types"][0].get("valid_end_at")
    if cutoff and datetime.fromisoformat(cutoff) <= now:
        raise ReviewError("The Standard sale window has closed. Review the existing draft in Luma before opening sales.")
    if PERKS in payload["description_md"] and not _perks_enabled():
        raise ReviewError("Member perks changed. Review the discount wording in the existing Luma draft before publishing.")
    _check_saved(writer, saved, False)
    if not cache.add(key + ":attempted", True, REVIEW_TTL):
        raise ReviewError("Publication is already in progress. Check the existing event in Luma.")
    try:
        writer.publish(saved["id"])
    except WriterError:
        # The update may have succeeded despite a timeout. Only read it back.
        logger.warning("Reconciling Luma publication %s after an uncertain response", saved["id"])
    result = _check_saved(writer, saved, True)
    logger.info("Verified public Luma event %s", saved["id"])
    return result


def dispatch(scope, action, source, value):
    """Only called after fresh workspace and roster authorization."""
    # A previously delivered message must not become another command.
    delivery = PREFIX + "delivery:" + source
    if not cache.add(delivery, True, REVIEW_TTL):
        raise ReviewError("This message was already received. Check the original response or the calendar.")
    if action == "preview":
        return _preview(scope, value, source)
    if action == "create":
        return _create(scope, value, source)
    if action == "publish":
        return _publish(scope, value, source)
    raise BriefError("Unsupported event action.")
