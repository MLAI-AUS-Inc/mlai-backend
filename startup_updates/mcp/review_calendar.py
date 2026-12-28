"""Ephemeral, grant-local review data. No scheduler, social clients or delivery path."""
import hashlib
import re
import time
from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.utils.timezone import now
from rest_framework.exceptions import APIException, PermissionDenied, Throttled, ValidationError

ACCOUNT_ID = "mlai_review_page"
LABEL = "MLAI review Page (test only, never publishes)"
_MELBOURNE = ZoneInfo("Australia/Melbourne")
_TTL = 86400
_LIMIT = 50
_ACCOUNT = {"id": ACCOUNT_ID, "label": LABEL, "platform": "facebook", "owner": "mlai",
            "available": True, "can_publish": False, "supports_video": False, "can_simulate": True}
_SIMULATION = {"simulation": True, "willPublish": False,
               "notice": "Reviewer test only. Text only, no links. Nothing is queued or published."}


def _iso(value):
    return value.isoformat().replace("+00:00", "Z")


def _read(key, args):
    try:
        start, end = (date.fromisoformat(args[field]) for field in ("start", "end"))
        if (args.keys() - {"start", "end", "offset"} or not 2000 <= start.year <= 2100
                or start.isoformat() != args["start"] or end.isoformat() != args["end"]
                or not 1 <= (end - start).days <= 42):
            raise ValueError
    except (TypeError, ValueError, KeyError):
        raise ValidationError("Use 1–42 Melbourne days as YYYY-MM-DD, end exclusive.") from None
    offset = args.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValidationError("Use a nonnegative calendar offset.")
    posts = [row["post"] for row in cache.get(key, {}).values()
             if args["start"] <= row["post"]["melbourne_time"][:10] < args["end"]]
    posts.sort(key=lambda post: (post["scheduled_for"], post["id"]))
    # The entire test calendar fits in the live tool's single-page limit.
    return {"accounts": [_ACCOUNT.copy()], "checked_at": _iso(now()),
            "posts": posts[offset:], "nextOffset": None}


def _record(key, request_id, args, at):
    # Serialise concurrent retries and the cap across workers on the shared cache.
    lock, nonce = key + ":lock", uuid4().hex
    deadline = time.monotonic() + 1
    while not cache.add(lock, nonce, timeout=30):
        if time.monotonic() >= deadline:
            raise Throttled(wait=1)
        time.sleep(0.02)
    try:
        rows = cache.get(key, {})
        if request_id in rows:
            if rows[request_id]["input"] != args:
                raise ValidationError("This test requestId has already been used with different inputs.")
            return rows[request_id]["post"]
        if len(rows) >= _LIMIT:
            raise ValidationError("This temporary review calendar is full.")
        post = {"id": "simulated_" + uuid4().hex, "account_id": ACCOUNT_ID,
                "status": "simulated", "content": args["content"], "scheduled_for": _iso(at),
                "melbourne_time": at.astimezone(_MELBOURNE).isoformat()}
        rows[request_id] = {"input": args, "post": post}
        cache.set(key, rows, timeout=_TTL)
        if cache.get(key, {}).get(request_id) != rows[request_id]:
            raise APIException("Could not verify the test entry. Check the review calendar.")
        return post
    finally:
        if cache.get(lock) == nonce:
            cache.delete(lock)


def _schedule(key, args):
    if args.get("accountId") != ACCOUNT_ID:
        raise PermissionDenied("Only the fictional review Page is available.")
    if (args.keys() != {"accountId", "requestId", "scheduledFor", "confirmed", "content"}
            or args["confirmed"] is not True):
        raise ValidationError("Confirm the exact text-only test post. No attachments or other options.")
    text = args["content"]
    if (not isinstance(text, str) or not text.strip() or len(text) > 3000
            or re.search(r"(?i)//|\b(?:https?|ftp|mailto|data|file|javascript):|\bwww\.|\w\.[a-z]{2,63}\b", text)):
        raise ValidationError("Supply 1–3000 characters of test text without links.")
    try:
        request_id = str(UUID(args["requestId"]))
        if request_id != args["requestId"].lower():
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValidationError("Use a UUID for requestId.") from None
    try:
        value = args["scheduledFor"]
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.0{1,6})?(?:Z|[+-]\d\d:[0-5]\d)", value):
            raise ValueError
        at = datetime.fromisoformat(value).astimezone(timezone.utc)
        current = now()
        if not current + timedelta(minutes=10) <= at <= current + timedelta(days=180):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValidationError("Use whole ISO seconds with offset, 10 minutes to 180 days ahead.") from None
    post = _record(key, request_id, args, at)
    return {"confirmed": True, "account": _ACCOUNT.copy(), "post": post}


def call(grant_id, name, arguments):
    """The caller must authenticate and authorise the reviewer grant before dispatch."""
    if not isinstance(grant_id, str) or not grant_id.strip():
        raise PermissionDenied("A review grant is required.")
    if not isinstance(arguments, dict) or name not in ("get_social_calendar", "schedule_social_post"):
        raise ValidationError("Use a supported review tool with an object of arguments.")
    key = "mlai-review-calendar:v1:" + hashlib.sha256(grant_id.encode()).hexdigest()
    operation = _read if name == "get_social_calendar" else _schedule
    return {**_SIMULATION, **operation(key, arguments)}
