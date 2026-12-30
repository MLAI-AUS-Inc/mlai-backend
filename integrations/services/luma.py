from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, time, timezone
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from django.conf import settings
from django.core import signing


MELBOURNE_TIMEZONE = "Australia/Melbourne"


# An explicit key, including an empty one from a disconnected account, must
# never grant the organisation access to the community calendars.
COMMUNITY_CALENDARS = object()


def community_luma_keys() -> dict[str, str]:
    """Return primary-first service credentials with stable CRM source names."""
    primary = str(getattr(settings, "LUMA_AUSTRALIAN_AI_API_KEY", "") or "").strip()
    legacy = str(getattr(settings, "LUMA_API_KEY", "") or "").strip()
    keys = {}
    if primary:
        keys["australian_ai"] = primary
    if legacy and legacy != primary and getattr(settings, "LUMA_LEGACY_SYNC_ENABLED", True):
        # Existing guest-sync checkpoints use this name for MLAI only.
        keys["community"] = legacy
    return keys


def community_luma_cache_scope() -> str:
    """Invalidate community projections when either calendar changes."""
    return hashlib.sha256(json.dumps(community_luma_keys()).encode()).hexdigest()[:16]


class LumaConfigurationError(RuntimeError):
    """Raised when the backend is missing Luma configuration."""


class LumaAPIError(RuntimeError):
    """Raised when Luma rejects or fails an API request."""

    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class LumaAttendeeReportService:
    """Fetch Luma events/guests and build attendee report payloads for Roo.

    Omit api_key for the community calendars. A supplied key always selects
    one account, even if that account is also a community calendar.
    """

    def __init__(
        self,
        *,
        api_key=COMMUNITY_CALENDARS,
        base_url: Optional[str] = None,
        session: Optional[requests.Session] = None,
        timeout: float = 30.0,
    ):
        keys = community_luma_keys() if api_key is COMMUNITY_CALENDARS else {}
        raw_api_key = next(iter(keys.values()), "") if api_key is COMMUNITY_CALENDARS else api_key
        raw_base_url = (
            base_url
            if base_url is not None
            else getattr(settings, "LUMA_BASE_URL", "https://public-api.luma.com")
        )
        self.api_key = str(raw_api_key or "").strip()
        self.base_url = str(raw_base_url or "https://public-api.luma.com").rstrip("/")
        self.session = session or requests.Session()
        self.timeout = timeout
        # Explicitly scoped clients (including founder accounts) never recurse.
        # Keep the original single-calendar path available for rollback.
        self._sources = []
        if "australian_ai" in keys:
            self._sources = [
                LumaAttendeeReportService(
                    api_key=key, base_url=self.base_url, session=self.session, timeout=timeout,
                )
                for key in keys.values()
            ]
        self._routes = None

    def _managed_events(self):
        """Map event ID to one authoritative record and client for this operation."""
        if self._routes is None:
            routes = {}
            for source in self._sources:
                for event in source.list_crm_events(strict_pagination=True):
                    event_id = _clean_string(event.get("id"))
                    if event_id and calendar_manages_luma_event(event):
                        routes.setdefault(event_id, (event, source))
            # A failed second scan must never leave a partial route table.
            self._routes = routes
        return self._routes

    def _guest_source(self, event_id):
        route = self._managed_events().get(event_id)
        if not route:
            raise LumaAPIError("No community calendar manages this event.", status_code=403)
        return route[1]

    def _ended_community_events(self, now_utc, *, event_date=None, tz=None, after=None):
        """Sort managed events by latest start, then ID for simultaneous events."""
        results = []
        for event_id, (event, _) in self._managed_events().items():
            start = _parse_datetime(event.get("start_at"))
            end = _parse_datetime(event.get("end_at"))
            if not start or not end or end > now_utc:
                continue
            if event_date is not None and start.astimezone(tz).date() != event_date:
                continue
            key = (-start.timestamp(), event_id)
            if after is None or key > after:
                results.append((key, event))
        return sorted(results, key=lambda item: item[0])

    def _community_ended_page(self, now_utc, cursor, limit):
        # A provider cursor belongs to only one calendar. Anchor merged pages
        # to a sort key so newer insertions cannot displace a page boundary.
        signer = signing.Signer(salt="integrations.luma.ended.v1")
        after = None
        if cursor:
            try:
                if not isinstance(cursor, str) or len(cursor) > 1024:
                    raise ValueError
                stamp, event_id = signer.unsign_object(cursor)
                after = (float(stamp), str(event_id))
            except (signing.BadSignature, ValueError, TypeError) as exc:
                raise LumaAPIError("Invalid community calendar cursor.", status_code=400) from exc
        rows = self._ended_community_events(now_utc, after=after)
        more = len(rows) > limit
        return {
            "events": [event for _, event in rows[:limit]],
            "has_more": more,
            "next_cursor": signer.sign_object(rows[limit - 1][0]) if more else None,
        }

    def get_calendar(self) -> Dict[str, Any]:
        """Read the authenticated calendar identity for this API key."""
        payload = self._get("/v1/calendars/get", params={})
        if not isinstance(payload.get("id"), str) or not payload["id"].strip():
            raise LumaAPIError("Luma did not return a calendar identity.")
        return payload

    def build_attendee_report(
        self,
        *,
        event_count: int = 3,
        event_date: Optional[date] = None,
        approval_status: str = "approved",
        include_csv: bool = False,
    ) -> Dict[str, Any]:
        if not self.api_key:
            raise LumaConfigurationError("No Luma calendar configured (LUMA_AUSTRALIAN_AI_API_KEY or LUMA_API_KEY).")

        count = max(1, min(int(event_count or 3), 10))
        if event_date:
            events = self.get_ended_events_for_date(event_date, count=count)
        else:
            events = self.get_recent_ended_events(count=count)

        report_events: List[Dict[str, Any]] = []
        total_guest_count = 0
        for event in events:
            guests = self.list_guests(
                event_id=str(event.get("id") or ""),
                approval_status=approval_status,
            )
            guest_count = len(guests)
            total_guest_count += guest_count

            event_report: Dict[str, Any] = {
                "event_id": event.get("id", ""),
                "event_name": event.get("name", ""),
                "event_url": event.get("url", ""),
                "start_at": event.get("start_at", ""),
                "end_at": event.get("end_at", ""),
                "approval_status": approval_status,
                "guest_count": guest_count,
                "checked_in_count": sum(1 for guest in guests if _guest_checked_in(guest)),
            }
            if include_csv:
                csv_content = self.build_attendee_csv(event, guests)
                event_report["csv"] = {
                    "filename": self.build_csv_filename(event),
                    "content_base64": base64.b64encode(csv_content.encode("utf-8")).decode("ascii"),
                    "content_type": "text/csv",
                }
            report_events.append(event_report)

        return {
            "events": report_events,
            "total_guest_count": total_guest_count,
        }

    def get_recent_ended_events(
        self,
        *,
        count: int = 3,
        now: Optional[datetime] = None,
        timezone_name: str = MELBOURNE_TIMEZONE,
    ) -> List[Dict[str, Any]]:
        now_utc = _local_now_utc(now, timezone_name)
        if self._sources:
            return [event for _, event in self._ended_community_events(now_utc)[:count]]
        events: List[Dict[str, Any]] = []
        cursor = None
        while len(events) < count:
            params: Dict[str, Any] = {
                "before": _isoformat_z(now_utc),
                "pagination_limit": 100,
                "sort_column": "start_at",
                "sort_direction": "desc",
                "status": "approved",
            }
            if cursor:
                params["pagination_cursor"] = cursor

            page = self._get("/v1/calendar/list-events", params=params)
            for event in page.get("entries", []):
                end_at = _parse_datetime(event.get("end_at"))
                if end_at and end_at <= now_utc:
                    events.append(event)
                    if len(events) >= count:
                        break

            if len(events) >= count or not page.get("has_more"):
                break
            cursor = page.get("next_cursor")
            if not cursor:
                break

        return events[:count]

    def list_all_events(self) -> List[Dict[str, Any]]:
        """Return the complete managed calendar catalogue without guest PII.

        Reconciliation needs future and in-progress events because tickets are
        commonly sold before an event ends. Attendance metrics continue to use
        the ended-event methods.
        """

        if not self.api_key:
            raise LumaConfigurationError("Luma API key is not configured for this connection.")
        if self._sources:
            return [event for event, _ in self._managed_events().values()]
        return self._paginate(
            "/v1/calendars/events/list",
            params={
                "pagination_limit": 100,
                "sort_column": "start_at",
                "sort_direction": "desc",
            },
        )

    def list_crm_events(self, *, strict_pagination: bool = False) -> List[Dict[str, Any]]:
        """Read all approved calendar listings, including view-only and external events.

        Unlike the managed-only reconciliation catalogue, CRM visibility does
        not imply permission to read guests. Exhaust pagination before callers
        write anything; malformed or incomplete pages must not look complete.
        """
        if not self.api_key:
            raise LumaConfigurationError("No Luma calendar configured (LUMA_AUSTRALIAN_AI_API_KEY or LUMA_API_KEY).")
        return self._calendar_listings(strict_pagination=strict_pagination)

    def _calendar_listings(self, *, after=None, strict_pagination=True):
        events = []
        cursor = None
        seen_cursors = set()
        for _ in range(10 if after else 100):
            params: Dict[str, Any] = {
                "pagination_limit": 100,
                "sort_column": "start_at",
                "sort_direction": "asc" if after else "desc",
                "status": "approved",
                "access": ["manage", "view"],
                "platforms": ["luma", "external"],
            }
            if after:
                params["after"] = _isoformat_z(after)
            if cursor:
                params["pagination_cursor"] = cursor
            page = self._get("/v1/calendars/events/list", params=params)
            entries = page.get("entries")
            if not isinstance(entries, list) or any(not isinstance(row, dict) for row in entries):
                raise LumaAPIError("Luma returned an invalid calendar page.")
            if strict_pagination and not isinstance(page.get("has_more"), bool):
                raise LumaAPIError("Luma omitted its calendar pagination state.")
            events.extend(entries)
            if not page.get("has_more"):
                return events
            cursor = str(page.get("next_cursor") or "").strip()
            if not cursor or cursor in seen_cursors:
                raise LumaAPIError("Luma returned incomplete calendar pagination.")
            seen_cursors.add(cursor)
        raise LumaAPIError("Luma calendar pagination exceeded the request budget.")

    def list_upcoming_events(
        self,
        *,
        now: Optional[datetime] = None,
        timezone_name: str = MELBOURNE_TIMEZONE,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Return public cards for the calendar's managed and listed events.

        The calendar API key can read private event settings and attendee data.
        This method therefore fails closed unless Luma explicitly marks an
        event public, then copies only the fields needed by MLAI Chat's Home
        screen. With no limit, exhaust calendar pagination; an incomplete scan
        is an error rather than a silently truncated calendar.
        """
        if not self.api_key:
            raise LumaConfigurationError("No Luma calendar configured (LUMA_AUSTRALIAN_AI_API_KEY or LUMA_API_KEY).")

        result_limit = max(1, min(int(limit), 10)) if limit is not None else None
        now_utc = _local_now_utc(now, timezone_name)
        events = {}
        restricted = set()
        for source in self._sources or [self]:
            for raw in source._calendar_listings(after=now_utc):
                event_id = _clean_string(raw.get("id"))
                if raw.get("visibility") != "public":
                    # If calendars disagree about visibility, withhold the card.
                    restricted.add(event_id)
                    continue
                event = _public_upcoming_event(raw, now_utc=now_utc)
                if event is None:
                    continue
                # Keep primary copy, but support old-calendar perks when the
                # primary calendar has only a public listing.
                card = events.setdefault(event["id"], event)
                card["mlai_managed"] |= event["mlai_managed"]
        public = [event for key, event in events.items() if key not in restricted]
        return sorted(public, key=lambda event: event["start_at"])[:result_limit]

    def get_ended_events_for_date(
        self,
        event_date: date,
        *,
        count: int = 1,
        now: Optional[datetime] = None,
        timezone_name: str = MELBOURNE_TIMEZONE,
    ) -> List[Dict[str, Any]]:
        tz = ZoneInfo(timezone_name)
        now_utc = _local_now_utc(now, timezone_name)
        if self._sources:
            rows = self._ended_community_events(now_utc, event_date=event_date, tz=tz)
            return [event for _, event in rows[:count]]
        before_utc = datetime.combine(event_date, time.max, tzinfo=tz).astimezone(timezone.utc)
        if before_utc > now_utc:
            before_utc = now_utc

        events: List[Dict[str, Any]] = []
        cursor = None
        while len(events) < count:
            params: Dict[str, Any] = {
                "before": _isoformat_z(before_utc),
                "pagination_limit": 100,
                "sort_column": "start_at",
                "sort_direction": "desc",
                "status": "approved",
            }
            if cursor:
                params["pagination_cursor"] = cursor

            page = self._get("/v1/calendar/list-events", params=params)
            stop = False
            for event in page.get("entries", []):
                start_at = _parse_datetime(event.get("start_at"))
                end_at = _parse_datetime(event.get("end_at"))
                if not start_at or not end_at:
                    continue

                start_local_date = start_at.astimezone(tz).date()
                if start_local_date == event_date and end_at <= now_utc:
                    events.append(event)
                    if len(events) >= count:
                        break
                elif start_local_date < event_date:
                    stop = True
                    break

            if len(events) >= count or stop or not page.get("has_more"):
                break
            cursor = page.get("next_cursor")
            if not cursor:
                break

        return events[:count]

    def collect_ended_event_attendance(
        self,
        *,
        approval_status: str = "approved",
        event_ids: Optional[Iterable[str]] = None,
        now: Optional[datetime] = None,
        timezone_name: str = MELBOURNE_TIMEZONE,
    ) -> List[Dict[str, Any]]:
        """Return every ended event with its registration and checked-in counts.

        Paginates the full calendar so callers can build a complete monthly
        history in one pass. Makes one get-guests call per event, so cost scales
        with the number of past events — acceptable for on-demand syncs. When
        ``event_ids`` is provided, only those events are counted (guests are not
        fetched for the rest).
        """
        if not self.api_key:
            raise LumaConfigurationError("Luma API key is not configured for this connection.")

        wanted = (
            {str(eid).strip() for eid in event_ids if str(eid).strip()}
            if event_ids is not None
            else None
        )
        now_utc = _local_now_utc(now, timezone_name)
        if self._sources:
            events = (event for _, event in self._ended_community_events(now_utc))
        else:
            events = self._single_calendar_ended_events(now_utc)
        results = []
        for event in events:
            event_id = _clean_string(event.get("id"))
            if wanted is not None and event_id not in wanted:
                continue
            guests = self.list_guests(event_id=event_id, approval_status=approval_status)
            results.append({
                "event": event,
                "start_at": _parse_datetime(event["start_at"]),
                "registration_count": len(guests),
                "checked_in_count": sum(1 for guest in guests if _guest_checked_in(guest)),
            })
        return results

    def _single_calendar_ended_events(self, now_utc):
        cursor = None
        seen = set()
        while True:
            page = self.list_ended_events(now=now_utc, cursor=cursor, limit=100)
            yield from page["events"]
            if not page["has_more"]:
                return
            cursor = page["next_cursor"]
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise LumaAPIError("Luma returned incomplete calendar pagination.")
            seen.add(cursor)

    def list_ended_events(
        self,
        *,
        now: Optional[datetime] = None,
        timezone_name: str = MELBOURNE_TIMEZONE,
        cursor: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Return one page of ended events (no per-event guest fetch) for pickers."""
        if not self.api_key:
            raise LumaConfigurationError("Luma API key is not configured for this connection.")

        now_utc = _local_now_utc(now, timezone_name)
        page_limit = max(1, min(int(limit or 50), 100))
        if self._sources:
            return self._community_ended_page(now_utc, cursor, page_limit)
        params: Dict[str, Any] = {
            "before": _isoformat_z(now_utc),
            "pagination_limit": page_limit,
            "sort_column": "start_at",
            "sort_direction": "desc",
            "status": "approved",
        }
        if cursor:
            params["pagination_cursor"] = cursor

        page = self._get("/v1/calendar/list-events", params=params)
        events: List[Dict[str, Any]] = []
        for event in page.get("entries", []):
            start_at = _parse_datetime(event.get("start_at"))
            if not start_at:
                continue
            end_at = _parse_datetime(event.get("end_at"))
            if end_at and end_at > now_utc:
                continue
            events.append(event)

        return {
            "events": events,
            "has_more": bool(page.get("has_more")),
            "next_cursor": page.get("next_cursor") or None,
        }

    def list_guests(
        self, *, event_id: str, approval_status: Optional[str] = "approved"
    ) -> List[Dict[str, Any]]:
        """Return an event's guests; ``approval_status=None`` returns every status."""
        if self._sources:
            return self._guest_source(event_id).list_guests(
                event_id=event_id, approval_status=approval_status,
            )
        params = {
            "event_id": event_id,
            "approval_status": approval_status,
            "pagination_limit": 100,
            "sort_column": "registered_at",
            "sort_direction": "asc",
        }
        return self._paginate("/v1/event/get-guests", params=params)

    def get_guest(self, *, event_id: str, identifier: str) -> Dict[str, Any]:
        """Fetch one detailed guest, including captured ticket orders."""

        if not self.api_key:
            raise LumaConfigurationError("Luma API key is not configured for this connection.")
        event_id = str(event_id or "").strip()
        identifier = str(identifier or "").strip()
        if not event_id or not identifier:
            raise LumaAPIError("Luma guest lookup requires an event and guest identifier.")
        if self._sources:
            return self._guest_source(event_id).get_guest(event_id=event_id, identifier=identifier)
        return self._get(
            "/v1/events/guests/get",
            params={"event_id": event_id, "id": identifier},
        )

    def _paginate(self, path: str, *, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        cursor = None
        seen = set()
        while True:
            page_params = dict(params)
            if cursor:
                page_params["pagination_cursor"] = cursor

            page = self._get(path, params=page_params)
            # CRM marks missing registrations removed. Never accept a partial
            # or malformed guest roster as an authoritative empty snapshot.
            rows = page.get("entries")
            if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                    or not isinstance(page.get("has_more"), bool)):
                raise LumaAPIError("Luma returned an invalid page.")
            entries.extend(rows)
            if not page["has_more"]:
                return entries
            cursor = page.get("next_cursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise LumaAPIError("Luma returned incomplete pagination.")
            seen.add(cursor)

    def _get(self, path: str, *, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self.api_key:
            raise LumaConfigurationError("Luma API key is not configured for this connection.")
        url = f"{self.base_url}{path}"
        headers = {"x-luma-api-key": self.api_key}
        try:
            response = self.session.get(url, headers=headers, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise LumaAPIError("Unable to reach Luma.") from exc

        status_code = getattr(response, "status_code", None)
        if status_code in (401, 403):
            raise LumaAPIError("Luma rejected the configured API key.", status_code=status_code)
        if status_code == 429:
            raise LumaAPIError("Luma rate-limited the attendee report request.", status_code=status_code)

        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            raise LumaAPIError("Luma returned an error.", status_code=status_code) from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise LumaAPIError("Luma returned an invalid JSON response.", status_code=status_code) from exc
        return payload if isinstance(payload, dict) else {}

    def build_attendee_csv(self, event: Dict[str, Any], guests: Iterable[Dict[str, Any]]) -> str:
        rows: List[Dict[str, Any]] = []
        question_headers: List[str] = []
        seen_questions = set()

        for guest in guests:
            row = self._guest_to_row(event, guest)
            for header in row:
                if header.startswith("question: ") and header not in seen_questions:
                    seen_questions.add(header)
                    question_headers.append(header)
            rows.append(row)

        headers = [
            "event_id",
            "event_name",
            "event_url",
            "event_start_at",
            "event_end_at",
            "guest_id",
            "user_id",
            "name",
            "first_name",
            "last_name",
            "email",
            "phone_number",
            "approval_status",
            "registered_at",
            "checked_in_at",
            "ticket_count",
            "ticket_names",
            "ticket_ids",
            "ticket_checked_in_at",
            "utm_source",
            "custom_source",
            "check_in_qr_code",
        ] + question_headers

        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        return output.getvalue()

    def build_csv_filename(self, event: Dict[str, Any]) -> str:
        start_at = _parse_datetime(event.get("start_at"))
        date_label = start_at.date().isoformat() if start_at else "unknown-date"
        slug = _slugify(str(event.get("name") or "event"))
        return f"luma-mlai-{date_label}-{slug}.csv"

    def _guest_to_row(self, event: Dict[str, Any], guest: Dict[str, Any]) -> Dict[str, Any]:
        guest_data = guest.get("guest") if isinstance(guest.get("guest"), dict) else guest
        tickets = _tickets_for_guest(guest_data)
        checked_in_values = [
            str(ticket.get("checked_in_at") or "").strip()
            for ticket in tickets
            if str(ticket.get("checked_in_at") or "").strip()
        ]
        checked_in_at = "; ".join(checked_in_values) or str(guest_data.get("checked_in_at") or "")

        row: Dict[str, Any] = {
            "event_id": event.get("id", ""),
            "event_name": event.get("name", ""),
            "event_url": event.get("url", ""),
            "event_start_at": event.get("start_at", ""),
            "event_end_at": event.get("end_at", ""),
            "guest_id": guest_data.get("id", ""),
            "user_id": guest_data.get("user_id", ""),
            "name": guest_data.get("user_name") or "",
            "first_name": guest_data.get("user_first_name") or "",
            "last_name": guest_data.get("user_last_name") or "",
            "email": guest_data.get("user_email") or "",
            "phone_number": guest_data.get("phone_number") or "",
            "approval_status": guest_data.get("approval_status") or "",
            "registered_at": guest_data.get("registered_at") or "",
            "checked_in_at": checked_in_at,
            "ticket_count": len(tickets),
            "ticket_names": "; ".join(_clean_string(ticket.get("name")) for ticket in tickets if _clean_string(ticket.get("name"))),
            "ticket_ids": "; ".join(_clean_string(ticket.get("id")) for ticket in tickets if _clean_string(ticket.get("id"))),
            "ticket_checked_in_at": "; ".join(checked_in_values),
            "utm_source": guest_data.get("utm_source") or "",
            "custom_source": guest_data.get("custom_source") or "",
            "check_in_qr_code": guest_data.get("check_in_qr_code") or "",
        }

        for answer in guest_data.get("registration_answers") or []:
            if not isinstance(answer, dict):
                continue
            label = _clean_string(answer.get("label")) or _clean_string(answer.get("question_id"))
            if not label:
                continue
            row[f"question: {label}"] = _answer_value(answer)

        return row


def _local_now_utc(now: Optional[datetime], timezone_name: str) -> datetime:
    tz = ZoneInfo(timezone_name)
    now_local = now or datetime.now(tz)
    if now_local.tzinfo is None:
        now_local = now_local.replace(tzinfo=tz)
    return now_local.astimezone(timezone.utc)


def _public_event_cover_url(value: Any) -> str:
    """Expose only public Luma CDN artwork, never credentials or arbitrary hosts."""
    if not isinstance(value, str) or len(value) > 4096:
        return ""
    value = value.strip()
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https"
            and url.hostname == "images.lumacdn.com"
            and not url.username
            and not url.password
            and url.port in (None, 443)
        ):
            return value
    except ValueError:
        pass
    return ""


def calendar_manages_luma_event(event: Dict[str, Any]) -> bool:
    """The calendar can issue coupons only for events it manages on Luma."""
    return event.get("access") == "manage" and event.get("platform") == "luma"


def _public_upcoming_event(
    event: Any,
    *,
    now_utc: datetime,
) -> Optional[Dict[str, Any]]:
    """Build the only Luma event shape that may cross the chat API boundary."""
    if not isinstance(event, dict) or str(event.get("visibility") or "").strip() != "public":
        return None

    event_id = str(event.get("id") or "").strip()[:255]
    name = str(event.get("name") or "").strip()[:255]
    event_url = str(event.get("url") or "").strip()[:2048]
    timezone_name = str(event.get("timezone") or "").strip()[:64]
    start_at = _parse_datetime(event.get("start_at"))
    end_at = _parse_datetime(event.get("end_at"))

    try:
        parsed_url = urlsplit(event_url)
        ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    if (
        not event_id
        or not name
        or not timezone_name
        or start_at is None
        or end_at is None
        or start_at < now_utc
        or end_at < start_at
        or parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
    ):
        return None

    description = event.get("description_md") or event.get("description")
    if not isinstance(description, str):
        description = ""

    return {
        "id": event_id,
        "mlai_managed": calendar_manages_luma_event(event),
        "cover_url": _public_event_cover_url(event.get("cover_url")),
        "name": name,
        "url": event_url,
        "start_at": _isoformat_z(start_at),
        "end_at": _isoformat_z(end_at),
        "timezone": timezone_name,
        "description": description[:20000],
    }


def _guest_checked_in(guest: Dict[str, Any]) -> bool:
    guest_data = guest.get("guest") if isinstance(guest.get("guest"), dict) else guest
    if str(guest_data.get("checked_in_at") or "").strip():
        return True
    return any(str(ticket.get("checked_in_at") or "").strip() for ticket in _tickets_for_guest(guest_data))


def _tickets_for_guest(guest: Dict[str, Any]) -> List[Dict[str, Any]]:
    tickets = guest.get("event_tickets")
    if isinstance(tickets, list):
        return [ticket for ticket in tickets if isinstance(ticket, dict)]
    ticket = guest.get("event_ticket")
    if isinstance(ticket, dict):
        return [ticket]
    return []


def _answer_value(answer: Dict[str, Any]) -> str:
    if answer.get("question_type") == "company":
        company = _clean_string(answer.get("answer_company") or answer.get("value") or answer.get("answer"))
        job_title = _clean_string(answer.get("answer_job_title"))
        return " - ".join(part for part in [company, job_title] if part)

    value = answer.get("answer")
    if value is None:
        value = answer.get("value")
    return _stringify_csv_value(value)


def _stringify_csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "; ".join(_stringify_csv_value(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    return str(value)


def _parse_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _isoformat_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_string(value: Any) -> str:
    return str(value or "").strip()


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:80] or "event"
