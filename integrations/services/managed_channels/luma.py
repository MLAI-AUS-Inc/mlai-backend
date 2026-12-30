"""Luma calendar metadata only. A guest or host record is never a room roster."""
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from typing import NamedTuple
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from crm.luma_guests import event_record
from integrations.services.luma import LumaAttendeeReportService


class _Calendar(NamedTuple):
    calendar_id: str
    api_key_env: str
    webhook_secret_env: str


def _calendars(config):
    # The original scope stays part of every room's durable identity, including
    # after legacy reads and deliveries have been switched off.
    if "primary_calendar_id" in config:
        primary = config["primary_calendar_id"]
        if not isinstance(primary, str) or not primary.strip() or primary == config["scope"]:
            raise ValueError("Invalid primary Luma calendar")
        yield _Calendar(primary, "LUMA_AUSTRALIAN_AI_API_KEY", "MANAGED_CHANNEL_AUSTRALIAN_AI_WEBHOOK_SECRET")
        if not getattr(settings, "LUMA_LEGACY_SYNC_ENABLED", True):
            return
    yield _Calendar(config["scope"], config.get("api_key_env", "LUMA_API_KEY"),
                    config.get("webhook_secret_env", "MANAGED_CHANNEL_LUMA_WEBHOOK_SECRET"))


def _signed_calendar(config, headers, body):
    parts = dict(part.partition("=")[::2] for part in headers.get("Webhook-Signature", "").split(","))
    stamp = parts.get("t", "")
    signature = parts.get("v1", "")
    if (not stamp.isascii() or not stamp.isdigit() or len(stamp) > 12
            or abs(time.time() - int(stamp)) > 300 or not signature.isascii()):
        raise PermissionError("Invalid Luma signature")
    signed = stamp.encode() + b"." + body
    matches = []
    for calendar in _calendars(config):
        secret = os.getenv(calendar.webhook_secret_env, "")
        if secret and hmac.compare_digest(signature, hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()):
            matches.append(calendar.calendar_id)
    if len(matches) != 1:
        raise PermissionError("Invalid or ambiguous Luma signature")
    return matches[0]


def decode_webhook(provider, config, headers, body):
    calendar_id = _signed_calendar(config, headers, body)
    payload = json.loads(body)
    action = payload.get("type")
    if action not in {"calendar.event.added", "event.created", "event.updated", "event.canceled"}:
        return None
    data = payload.get("data") or {}
    # calendar.event.added omits the listing calendar ID. Its nested calendar
    # can be a different owner. The unique signer identifies the subscription,
    # and this refresh hint never supplies authoritative event metadata.
    check_calendar = action.startswith("event.") or ("primary_calendar_id" in config and "calendar_id" in data)
    if check_calendar and data.get("calendar_id") != calendar_id:
        raise PermissionError("Unexpected Luma calendar")
    event_id = data.get("id")
    delivery = headers.get("Webhook-Id")
    if not all(isinstance(value, str) and 0 < len(value) <= 255 for value in (delivery, event_id)):
        raise ValueError("Invalid Luma webhook identifiers")
    return delivery, event_id, "canceled" if action == "event.canceled" else "refresh"


def event_status(start, end, now):
    if end and now >= end:
        return "ended"
    if start and now < start:
        return "scheduled"
    if start and end:
        return "live"
    return "unknown"


def _instant(value):
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if not isinstance(parsed, datetime) or timezone.is_naive(parsed):
        raise ValueError("Invalid event time")
    return parsed


def snapshot(raw, config, now=None):
    event = event_record(raw)
    if not event or not raw.get("name") or not isinstance(raw.get("id"), str):
        raise ValueError("Invalid Luma calendar listing")
    start, end = _instant(raw.get("start_at")), _instant(raw.get("end_at"))
    if start and end and end < start:
        raise ValueError("Invalid Luma event schedule")
    url = urlsplit(event.url)
    safe_url = event.url if (url.scheme == "https" and url.hostname and not url.username and not url.password
                             and "\\" not in event.url and not any(ord(c) < 32 for c in event.url)) else ""
    public = raw.get("visibility") == "public"
    # External listings have no visibility flag. The configured calendar may
    # explicitly authorize its approved external listings for public discussion.
    if raw.get("platform") == "external":
        public = config.get("public_external_listings") is True and (public or raw.get("visibility") is None)
    return {
        "external_id": event.luma_event_id, "platform": raw.get("platform", "luma"),
        "title": event.name, "url": safe_url, "start_at": start.isoformat() if start else "",
        "end_at": end.isoformat() if end else "", "timezone": event.timezone,
        "status": event_status(start, end, now or timezone.now()),
        "visibility": "public" if public else "private",
        "public_authorized": public and config.get("public_event_rooms") is True,
    }


def _services(config):
    services = []
    for calendar in _calendars(config):
        key = os.getenv(calendar.api_key_env, "").strip()
        if not key:
            raise PermissionError("Missing Luma calendar key")
        service = LumaAttendeeReportService(api_key=key, timeout=8)
        if service.get_calendar().get("id") != calendar.calendar_id:
            raise PermissionError("Unverified Luma calendar identity")
        services.append(service)
    return services


def _listings(services, config):
    # Read every approved page from every source before returning a result.
    # A partial inventory cannot safely establish visibility or absence.
    listings = {}
    for service in services:
        seen = set()
        for row in service.list_crm_events(strict_pagination=True):
            item = snapshot(row, config)
            key = item["external_id"]
            if key != row["id"] or key in seen:
                raise ValueError("Invalid or duplicate Luma listing ID")
            seen.add(key)
            primary = listings.setdefault(key, item)
            if (primary["platform"] != item["platform"]
                    or item["platform"] == "external" and primary["url"] != item["url"]):
                raise ValueError("Conflicting Luma listing identities")
            if item["visibility"] != "public":
                primary.update(visibility="private", public_authorized=False)
    return listings


def inventory(provider, config):
    return list(_listings(_services(config), config).values())


def get_snapshot(provider, config, external_id, previous=None):
    services = _services(config)
    if "primary_calendar_id" not in config:
        for row in services[0].list_crm_events(strict_pagination=True):
            if row.get("id") == external_id:
                return snapshot(row, config)
    else:
        match = _listings(services, config).get(external_id)
        if match is not None:
            return match
    for service in services:
        confirm_missing(service, external_id, previous or {})
    return None


def confirm_missing(service, external_id, previous):
    platform = previous.get("platform", "luma")
    if platform == "external" and not previous.get("url"):
        raise ValueError("Cannot confirm external listing identity")
    params = {"platform": platform}
    if platform == "external":
        params["url"] = previous["url"]
    else:
        params["event_id"] = external_id
    body = service._get("/v1/calendars/events/lookup", params=params)
    if "event" not in body:
        raise ValueError("Incomplete calendar lookup")
    record = body["event"]
    if record is None or (isinstance(record, dict) and record.get("status") == "rejected"):
        return None
    raise ValueError("Calendar listing requires revalidation")


def status_now(snapshot_data):
    return event_status(_instant(snapshot_data.get("start_at")), _instant(snapshot_data.get("end_at")),
                        timezone.now())
