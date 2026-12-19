"""A live view of new MLAI publishing jobs. Zernio is the only delivery queue."""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils.crypto import constant_time_compare, salted_hmac

from .admin_access import AdminError, require_mlai_admin
from .socials_zernio import ZernioClient, ZernioError

logger = logging.getLogger(__name__)
MELBOURNE = ZoneInfo("Australia/Melbourne")
LEAD = timedelta(minutes=10)
RESOURCE = re.compile(r"[A-Za-z0-9_-]{1,100}")
PLATFORMS = {"linkedin": "linkedin.com", "instagram": "instagram.com",
             "facebook": "facebook.com", "tiktok": "tiktok.com", "twitter": "x.com"}
PUBLIC_URL = URLValidator(schemes=["https"])


class CalendarError(Exception):
    """A bounded, client-safe failure. Never forward provider messages or URLs."""

    def __init__(self, code="invalid"):
        self.code = code
        super().__init__(code)


def _text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise CalendarError()
    return value.strip()


def _identifier(value):
    if not isinstance(value, str) or not RESOURCE.fullmatch(value):
        raise CalendarError()
    return value


def _uuid(value):
    try:
        return str(UUID(_text(value, 36)))
    except ValueError:
        raise CalendarError() from None


def _ids(values):
    if not isinstance(values, list):
        raise CalendarError()
    return {_uuid(value) for value in values}


def _sign(*parts):
    return salted_hmac("community_chat.socials.v1", json.dumps(parts, sort_keys=True), algorithm="sha256").hexdigest()


@dataclass(frozen=True)
class Destination:
    """Validated provider identity and permissions for one verified Chat actor."""

    id: str
    platform: str
    label: str
    profile: str
    actor: str
    username: str
    owner: str
    organization_urn: str | None
    can_publish: bool
    api_key: str = field(repr=False)

    @property
    def facebook_page_id(self):
        """Keep the entire actor pinned, but send only its Page component to Zernio."""
        match = re.fullmatch(r"(?:[0-9]+:page:)?([0-9]+)", self.actor)
        if not match:
            raise ZernioError("unavailable")
        return match[1]

    def marker(self, request_id):
        # The marker survives edits made directly in the provider dashboard.
        signature = _sign(settings.COMMUNITY_CHAT_RELAY_URL, self.profile, self.id, self.platform,
                          self.actor, self.organization_urn, self.owner, request_id)
        return f"mlai1.{request_id}.{signature}"

    def owns(self, post):
        external = post.get("externalId")
        if not isinstance(external, str) or not re.fullmatch(r"mlai1\.[0-9a-f-]{36}\.[0-9a-f]{64}", external):
            return False
        return constant_time_compare(external, self.marker(external.split(".")[1]))

    def client(self):
        client = ZernioClient(self.api_key)
        account = client.get_account(self.id)
        if not (
            account.get("id") == self.id and account.get("platform") == self.platform
            and account.get("profileId") == self.profile and account.get("platformUserId") == self.actor
            and account.get("username") == self.username and account.get("status") == "connected"
            and account.get("platformStatus") == "active" and account.get("isActive") is True
            and account.get("isEnabled") is True and account.get("needsReconnection") is False
        ):
            raise ZernioError("unavailable")
        if self.platform == "facebook":
            page = client.default_destination(self.id)
            if page.get("kind") != "page" or page.get("id") != self.facebook_page_id:
                raise ZernioError("unavailable")
        if self.platform == "linkedin":
            default = client.default_destination(self.id)
            if self.organization_urn:
                if default.get("kind") != "organization" or default.get("urn") != self.organization_urn:
                    raise ZernioError("unavailable")
            elif default.get("kind") != "member" or default.get("id") != "personal":
                raise ZernioError("unavailable")
        return client


def destinations_for(user):
    """Deny malformed grants and never offer a personal destination to a colleague."""
    if not settings.SOCIALS_ENABLED:
        return {}
    try:
        actor = _uuid(str(user.community_chat_profile_id))
        rows = json.loads(settings.SOCIALS_ACCOUNTS)
        keys = json.loads(settings.SOCIALS_ZERNIO_KEYS)
        if not isinstance(rows, list) or len(rows) > 6 or not isinstance(keys, dict):
            return {}
        found, seen, owners = {}, set(), {}
        for row in rows:
            if not isinstance(row, dict):
                return {}
            account = _identifier(row["id"])
            platform = row["platform"]
            if account in seen or platform not in PLATFORMS:
                return {}
            seen.add(account)
            profile = _identifier(row["profile_id"])
            key = _text(keys[profile], 512)
            personal = row["owner"] != "mlai"
            if personal and platform in ("facebook", "tiktok"):
                return {}
            owner = _uuid(row["owner"]) if personal else "mlai"
            # One private provider profile/key may never double as a shared grant.
            if owners.setdefault(key, owner) != owner:
                return {}
            publishers = _ids(row.get("publishers", []))
            viewers = _ids(row.get("viewers", []))
            if personal and (publishers | viewers) - {owner}:
                return {}
            org = row.get("organization_urn")
            if platform == "linkedin" and not personal:
                if not isinstance(org, str) or not re.fullmatch(r"urn:li:organization:[0-9]+", org):
                    return {}
            elif org is not None:
                return {}
            grant = Destination(account, platform, _text(row["label"], 100), profile,
                                _text(row["platform_user_id"], 255), _text(row["username"], 255),
                                owner, org, actor in publishers, key)
            if actor in viewers | publishers:
                found[account] = grant
        return found
    except (AttributeError, KeyError, TypeError, ValueError, CalendarError):
        return {}


def _instant(value):
    try:
        parsed = datetime.fromisoformat(_text(value, 40))
        if parsed.tzinfo is None:
            raise CalendarError()
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise CalendarError() from None


def _when(value):
    at = _instant(value)
    now = datetime.now(timezone.utc)
    if not now + LEAD <= at <= now + timedelta(days=180) or at.microsecond:
        raise CalendarError()
    return at


def _iso(value):
    return value.isoformat().replace("+00:00", "Z")


def _window(start, end):
    try:
        first = date.fromisoformat(_text(start, 10))
        last = date.fromisoformat(_text(end, 10))
        if not 1 <= (last - first).days <= 42 or not 2000 <= first.year <= 2100:
            raise CalendarError()
        return tuple(datetime.combine(day, time.min, MELBOURNE).astimezone(timezone.utc) for day in (first, last))
    except ValueError:
        raise CalendarError() from None


def _https(value):
    try:
        PUBLIC_URL(_text(value, 2048))
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (parsed.scheme == "https" and parsed.port in {None, 443} and parsed.username is None
                and not parsed.fragment and re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,63}", host)
                and not host.endswith((".local", ".internal", ".localhost", ".lan", ".home"))):
            return parsed
    except (ValueError, ValidationError):
        pass
    raise CalendarError()


def _permalink(value, platform):
    try:
        host = _https(value).hostname
        domain = PLATFORMS[platform]
        domains = (domain, "twitter.com") if platform == "twitter" else (domain,)
        if any(host == d or host.endswith("." + d) for d in domains):
            return value
    except CalendarError:
        pass
    return None


def _images(post):
    """Only the pilot's zero or one image form can be edited."""
    leg = post["platforms"][0]
    media = leg.get("customMedia") or post.get("mediaItems") or []
    if not isinstance(media, list) or len(media) > 1:
        return None
    if not media:
        return ()
    item = media[0]
    if isinstance(item, dict) and item.get("type") == "image" and isinstance(item.get("url"), str):
        return (item["url"],)
    return None


def _snapshot(grant, post):
    """Reject out-of-scope, mixed-target and unrecognised jobs before returning any text."""
    legs = post.get("platforms")
    if not (grant.owns(post) and post.get("profileId", "") in (None, grant.profile) and isinstance(legs, list)
            and len(legs) == 1 and isinstance(legs[0], dict)):
        raise CalendarError("conflict")
    leg = legs[0]
    options = leg.get("platformOptions") or {}
    if (leg.get("accountId") != grant.id or leg.get("platform") != grant.platform
            or leg.get("profileId") != grant.profile or not isinstance(options, dict)
            or (grant.platform == "facebook" and options.get("pageId") != grant.facebook_page_id)
            or options.get("organizationUrn") != grant.organization_urn):
        raise CalendarError("conflict")
    # Directly scheduled posts may have a null profile at the top level.
    # The sole destination above must always identify the pinned profile.
    # Zernio can echo the common time on each destination, even without an override.
    common = _instant(post.get("scheduledFor"))
    actual = _instant(leg["scheduledFor"]) if leg.get("scheduledFor") else common
    state, target = post.get("status"), leg.get("status")
    status = "unknown"
    if state == "published" and target == "published" and leg.get("platformPostId") and not leg.get("removedFromPlatformAt"):
        status = "published"
    elif state == "scheduled" and target == "pending" and not leg.get("deferral") and not leg.get("hold"):
        status = "scheduled"
    elif state == "publishing" or target in ("processing", "uploading"):
        status = "publishing"
    elif state in ("failed", "cancelled") and target == state:
        status = state
    images = _images(post)
    recycling = post.get("recycling") or {}
    editable = (
        grant.can_publish and status == "scheduled" and actual == common
        and not (grant.platform == "twitter" and (options.get("threadItems") or options.get("article")))
        and not post.get("fromQueue") and not post.get("recycledFromPostId")
        and isinstance(recycling, dict) and not recycling.get("enabled") and not post.get("warnings")
        and images is not None and (grant.platform not in ("instagram", "tiktok") or len(images) == 1)
        and actual >= datetime.now(timezone.utc) + LEAD
    )
    content = leg.get("customContent") or post.get("content")
    return {
        "id": _identifier(post.get("id")), "account_id": grant.id,
        "content": content if isinstance(content, str) else "",
        "status": status, "scheduled_for": _iso(actual), "can_edit": editable,
        # Optional display fields such as username differ between list and detail.
        "revision": _sign(post["id"], post["externalId"], _iso(_instant(post.get("updatedAt"))),
                          state, actual.isoformat(), content, images, leg.get("id"), target, options,
                          common.isoformat()),
        "url": _permalink(leg.get("platformPostUrl"), grant.platform) if status == "published" else None,
    }


def _load(grant, start, end):
    account = {"id": grant.id, "label": grant.label, "platform": grant.platform,
               "owner": "mlai" if grant.owner == "mlai" else "personal",
               "can_publish": False, "available": False}
    posts = {}
    try:
        client = grant.client()
        rows = client.list_posts(grant.id, _iso(start), _iso(end))
        for raw in rows:
            if not grant.owns(raw):
                continue
            row = _snapshot(grant, raw)
            if start <= _instant(row["scheduled_for"]) < end:
                if row["id"] in posts and posts[row["id"]] != row:
                    raise CalendarError("conflict")
                posts[row["id"]] = row
        account.update(available=True, can_publish=grant.can_publish)
        if grant.platform == "tiktok" and grant.can_publish:
            try:
                account["audiences"] = client.photo_audiences(grant.id)
            except ZernioError:
                account["audiences"] = []  # Keep cancellation available during a creator lookup outage.
        return account, list(posts.values())
    except (ZernioError, CalendarError, AttributeError, TypeError):
        # Do not turn a bad page, identity mismatch or outage into a blank healthy schedule.
        return account, []


def calendar(user, start, end, *, include_x=False):
    """Read the effective times on every refresh, including changes made outside Chat."""
    require_mlai_admin(user)
    grants = destinations_for(user)
    # Older clients reject the entire response on an unknown network.
    if not include_x:
        grants = {k: g for k, g in grants.items() if g.platform != "twitter"}
    if not grants:
        raise AdminError()
    start, end = _window(start, end)
    accounts, posts = [], []
    with ThreadPoolExecutor(max_workers=len(grants)) as pool:
        jobs = [pool.submit(_load, grant, start, end) for grant in grants.values()]
        for job in jobs:
            account, rows = job.result()
            accounts.append(account)
            posts.extend(rows)
    return {"accounts": accounts, "posts": sorted(posts, key=lambda row: row["scheduled_for"]),
            "checked_at": _iso(datetime.now(timezone.utc))}


def _verify(grant, client, post_id, target, marker, content, images, expected_options):
    try:
        raw = client.get_post(post_id)
        row = _snapshot(grant, raw)
        options = raw["platforms"][0].get("platformOptions") or {}
        if any(options.get(k) != v for k, v in expected_options.items()):
            raise CalendarError("unverified")
        if (row["id"] == post_id and raw["externalId"] == marker and row["can_edit"]
                and _instant(row["scheduled_for"]) == target and not raw.get("warnings")
                and row["content"] == content and _images(raw) == images):
            return {"confirmed": True, "post": row}
    except (CalendarError, ZernioError, AttributeError, TypeError):
        pass
    raise CalendarError("unverified")


def _create(grant, data):
    target = _when(data.get("scheduled_for"))
    limit = {"instagram": 2200, "twitter": 280}.get(grant.platform, 3000)
    content = _text(data.get("content"), limit)
    image = data.get("image_url") or None
    expected_options = {}
    if grant.platform == "tiktok":
        if (data.get("consent") is not True or not isinstance(data.get("own_brand"), bool)
                or not data.get("audience") or len(content) > 90 or "#" in content or "://" in content):
            raise CalendarError()
        expected_options = {
            "privacyLevel": data["audience"],
            "commercialContentType": "brand_organic" if data["own_brand"] else "none",
        }
    if grant.platform in ("instagram", "tiktok") or image is not None:
        if not _https(image).path.lower().endswith((".jpeg", ".jpg")):
            raise CalendarError()
    images = (image,) if image else ()
    marker = grant.marker(_uuid(data.get("request_id")))
    client = grant.client()
    # Stable request IDs protect retries beyond the provider's short idempotency window.
    existing = client.find_posts(grant.id, marker)
    if len(existing) > 1:
        raise CalendarError("conflict")
    if existing:
        return _verify(grant, client, existing[0].get("id"), target, marker, content, images, expected_options)
    try:
        result = client.create_post(
            account_id=grant.id, platform=grant.platform, content=content, image_url=image,
            organization_urn=grant.organization_urn, scheduled_for=_iso(target),
            external_id=marker, idempotency_key=marker,
            page_id=grant.facebook_page_id if grant.platform == "facebook" else None,
            audience=data.get("audience"), consent=data.get("consent"), own_brand=data.get("own_brand"),
        )
    except ZernioError as exc:
        if exc.code in ("invalid", "unauthorized", "rate_limited", "conflict"):
            raise
        try:
            candidates = client.find_posts(grant.id, marker)
        except ZernioError:
            candidates = []
        if len(candidates) != 1:
            raise CalendarError("unverified") from None
        result = candidates[0]
    if result.get("warnings"):
        raise CalendarError("unverified")
    return _verify(grant, client, result.get("id"), target, marker, content, images, expected_options)


def _change(grant, post_id, data, cancel):
    client = grant.client()
    raw = client.get_post(post_id)
    before = _snapshot(grant, raw)
    if (before["id"] != post_id or not before["can_edit"]
            or not constant_time_compare(before["revision"], _text(data.get("revision"), 128))):
        raise CalendarError("conflict")
    target = None if cancel else _when(data.get("scheduled_for"))
    # Competing edits of the same revision cannot both pass the preflight.
    # Expire the claim rather than releasing another worker's claim on timeout.
    if not cache.add("socials:edit:" + before["revision"], True, timeout=60):
        raise CalendarError("conflict")
    if cancel:
        try:
            client.cancel_post(post_id)
        except ZernioError as exc:
            # A refused DELETE leaves the job scheduled. A failed read after
            # an accepted DELETE is different and remains unverified below.
            if exc.code == "rate_limited":
                raise
            if exc.code in ("invalid", "conflict", "not_found"):
                raise CalendarError("conflict") from None
            raise CalendarError("unverified") from None
        try:
            client.get_post(post_id)
        except ZernioError as exc:
            if exc.code == "not_found":
                return {"confirmed": True}
        raise CalendarError("unverified")
    try:
        result = client.reschedule_post(post_id, _iso(target))
        if result.get("warnings"):
            raise CalendarError("unverified")
    except ZernioError as exc:
        if exc.code in ("invalid", "conflict", "not_found", "rate_limited", "unauthorized"):
            raise
    return _verify(grant, client, post_id, target, raw["externalId"], before["content"], _images(raw),
                   raw["platforms"][0].get("platformOptions") or {})


def write(user, data, *, post_id=None, cancel=False):
    """Authenticate the destination again on every write and verify provider state."""
    require_mlai_admin(user)
    if not isinstance(data, dict):
        raise CalendarError()
    grant = destinations_for(user).get(_identifier(data.get("account_id")))
    if not grant or not grant.can_publish:
        raise AdminError()
    action = "create" if post_id is None else "cancel" if cancel else "move"
    outcome = "unverified"
    try:
        if post_id is None:
            result = _create(grant, data)
        else:
            result = _change(grant, _identifier(post_id), data, cancel)
        outcome = "confirmed"
        return result
    except ZernioError as exc:
        outcome = exc.code
        code = {"not_found": "conflict", "conflict": "conflict", "invalid": "invalid",
                "rate_limited": "rate_limited"}.get(exc.code, "unavailable")
        raise CalendarError(code) from None
    except CalendarError as exc:
        outcome = exc.code
        raise
    finally:
        logger.info("socials.%s actor=%s account=%s outcome=%s", action, user.pk, _sign(grant.id)[:12], outcome)
