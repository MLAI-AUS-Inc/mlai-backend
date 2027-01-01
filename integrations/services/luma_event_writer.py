"""Narrow Luma write boundary for one Australian AI event setup operation.

Use a new writer per operation. The caller owns approval, idempotency and
recovery of ambiguous outcomes. A remote write is never retried here.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

import requests
from django.conf import settings

CALENDAR_ID = "cal-6pbDQirawtBYeVZ"
_BASE = "https://public-api.luma.com/v1"
_MAX_PAGES = 5
_INVALID = "Luma returned incomplete event information."
_EVENT_ID = re.compile(r"evt-[A-Za-z0-9_-]{1,100}")
# Luma rewrites uploaded asset URLs in event Markdown to its delivery URLs.
_IMAGE = re.compile(r"https://images\.lumacdn\.com/cdn-cgi/(?:image|media)/[^/\s()]+/")


class WriterError(RuntimeError):
    """Safe for the caller. Never include response text, credentials or PII."""


def _instant(value):
    try:
        if isinstance(value, str):
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise WriterError(_INVALID)


def _same_time(actual, expected):
    if expected is None or actual is None:
        return expected is actual
    try:
        return _instant(actual) == _instant(expected)
    except WriterError:
        return False


def _name(value):
    if not isinstance(value, str) or not value.strip():
        raise WriterError(_INVALID)
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _markdown(value):
    if not isinstance(value, str):
        return None
    # Preserve link targets, alt text and the order of the copy. Luma's
    # editor serialises list markers, escapes and paragraph breaks differently.
    value = _IMAGE.sub("https://images.lumacdn.com/", value)
    value = re.sub(r"(?m)^[ \t]*[-*+][ \t]+", "- ", value)
    value = re.sub(r"\\([!.,:()\[\]_-])", r"\1", value)
    return " ".join(value.replace("\u200b", "").split())


def _same_fields(actual, expected, keys):
    # In Python 1 == True, but 1 is not evidence of a provider boolean.
    return all(
        key in actual and key in expected
        and type(actual[key]) is type(expected[key]) and actual[key] == expected[key]
        for key in keys
    )


def _questions_match(rows, expected):
    if not isinstance(rows, list) or not isinstance(expected, list) or len(rows) != len(expected):
        return False
    for row, question in zip(rows, expected):
        if not isinstance(row, dict) or not _same_fields(
            row, question, ("question_type", "label", "required")
        ):
            return False
        if question["question_type"] == "select":
            if row.get("options") != question.get("options"):
                return False
            if row.get("multiple", False) is not question.get("multiple", False):
                return False
    return True


def _tickets_match(rows, expected):
    # The first visible ticket is the default. Compare in display order.
    if not isinstance(rows, list) or not expected or len(rows) != len(expected):
        return False
    for row, ticket in zip(rows, expected):
        keys = ("type", "name", "require_approval", "max_capacity")
        if ticket["type"] == "paid":
            keys += ("currency", "cents")
        if not isinstance(row, dict) or not _same_fields(row, ticket, keys):
            return False
        if row.get("is_hidden") is not False or row.get("is_flexible") is not False:
            return False
        for key in ("valid_start_at", "valid_end_at"):
            if not _same_time(row.get(key), ticket.get(key)):
                return False
    return True


def _mismatches(event, payload, published):
    expected = {**payload, "visibility": "public" if published else "private", "registration_open": published}
    issues = []
    # Luma derives this flag from currently available tickets. It only
    # becomes meaningful when the listing is open for registration.
    if published and event.get("require_approval") is not True:
        issues.append("require_approval")
    for field in (
        "name", "timezone", "visibility", "registration_open", "max_capacity",
        "waitlist_status", "show_guest_list", "can_register_for_multiple_tickets",
        "reminders_disabled", "location_visibility",
    ):
        if not _same_fields(event, expected, (field,)):
            issues.append(field)
    for field in ("start_at", "end_at"):
        if not _same_time(event.get(field), expected.get(field)):
            issues.append(field)
    if "slug" in expected and event.get("url") not in (
        expected["slug"], f"https://luma.com/{expected['slug']}",
    ):
        issues.append("slug")
    if "geo_address_json" in expected:
        location = event.get("geo_address_json")
        if not isinstance(location, dict) or location.get("address") != expected["geo_address_json"]["address"]:
            issues.append("geo_address_json")
    if event.get("meeting_url") != expected.get("meeting_url"):
        issues.append("meeting_url")
    for field in ("description_md", "confirmation_email_md", "pending_approval_email_md", "cover_url"):
        if field in expected and _markdown(event.get(field)) != _markdown(expected[field]):
            issues.append(field)
    feedback = event.get("feedback_email")
    if not isinstance(feedback, dict) or feedback.get("enabled") is not True:
        issues.append("feedback_email")
    if not _questions_match(event.get("registration_questions"), expected.get("registration_questions")):
        issues.append("registration_questions")
    return issues


class LumaWriter:
    def __init__(self):
        self._key = (getattr(settings, "LUMA_AUSTRALIAN_AI_API_KEY", None) or "").strip()
        if not self._key:
            raise WriterError("The Australian AI calendar is not configured.")
        self._verified = False

    def _request(self, method, path, *, params=None, body=None):
        try:
            response = requests.request(
                method, _BASE + path, headers={"x-luma-api-key": self._key},
                params=params, json=body, allow_redirects=False, timeout=(3, 6),
            )
            if not 200 <= response.status_code < 300:
                raise WriterError("Luma did not confirm the request.")
            data = response.json()
        except (requests.RequestException, ValueError, RecursionError):
            raise WriterError("The Luma request could not be verified.") from None
        if not isinstance(data, dict):
            raise WriterError(_INVALID)
        return data

    def verify_calendar(self) -> None:
        self._verified = False
        info = self._request("GET", "/calendars/get")
        if (info.get("id") != CALENDAR_ID or info.get("slug") != "australian-ai"
                or info.get("launch_status") != "launched"):
            raise WriterError("Could not verify the active Australian AI calendar.")
        self._verified = True

    def _require_calendar(self):
        if not self._verified:
            self.verify_calendar()

    def find_duplicate(self, payload: dict) -> bool:
        self._require_calendar()
        start = _instant(payload["start_at"])
        name = _name(payload["name"])
        # Use the calendar-authenticated catalogue, not the public feed. The
        # window straddles the instant so inclusive/exclusive bounds both work.
        params = {
            "after": (start - timedelta(minutes=1)).isoformat(),
            "before": (start + timedelta(minutes=1)).isoformat(),
            "sort_column": "start_at",
            "access": ["manage", "view"],
            "pagination_limit": 100,
        }
        seen = set()
        for _ in range(_MAX_PAGES):
            page = self._request("GET", "/calendars/events/list", params=dict(params))
            rows = page.get("entries")
            if not isinstance(rows, list) or not isinstance(page.get("has_more"), bool):
                raise WriterError(_INVALID)
            for row in rows:
                if not isinstance(row, dict):
                    raise WriterError(_INVALID)
                if _instant(row.get("start_at")) == start and _name(row.get("name")) == name:
                    return True
            if not page["has_more"]:
                return False
            cursor = page.get("next_cursor")
            if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
                raise WriterError(_INVALID)
            seen.add(cursor)
            params["pagination_cursor"] = cursor
        raise WriterError("The Australian AI calendar scan did not finish.")

    def create(self, payload: dict) -> str:
        if payload.get("visibility") != "private" or payload.get("registration_open") is not False:
            raise WriterError("Create requires an unlisted event with registration closed.")
        self._require_calendar()
        data = self._request("POST", "/events/create", body=payload)
        event_id = data.get("id")
        if not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id):
            raise WriterError(_INVALID)
        return event_id

    def verify(self, event_id: str, payload: dict, *, published: bool = False) -> list[str]:
        self._require_calendar()
        event = self._request("GET", "/events/get", params={"event_id": event_id})
        if (event.get("id") != event_id or event.get("calendar_id") != CALENDAR_ID
                or event.get("access") != "manage" or event.get("platform") != "luma"):
            return ["identity"]
        issues = _mismatches(event, payload, published)
        tickets = self._request(
            "GET", "/events/ticket-types/list", params={"event_id": event_id, "include_hidden": "true"},
        )
        if not _tickets_match(tickets.get("entries"), payload.get("ticket_types")):
            issues.append("ticket_types")
        return issues

    def publish(self, event_id: str) -> None:
        self._require_calendar()
        self._request("POST", "/events/update", body={
            "event_id": event_id, "visibility": "public", "registration_open": True, "suppress_email": True,
        })
