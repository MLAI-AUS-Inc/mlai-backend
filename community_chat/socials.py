"""A live view of new MLAI publishing jobs. Zernio is the only delivery queue."""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.core.cache import cache, caches
from django.core.cache.backends.redis import RedisCache
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils.crypto import constant_time_compare, salted_hmac

from .admin_access import AdminError, require_mlai_admin
from .socials_slots import HORIZON, LEAD, MELBOURNE, first_free, midnight, occupied_days
from .socials_zernio import MEDIA_CDN, ZernioClient, ZernioError, tiktok_options, youtube_options

logger = logging.getLogger(__name__)
MAX_CONFIGURED = 32
RESOURCE = re.compile(r"[A-Za-z0-9_-]{1,100}")
PLATFORMS = {"linkedin": "linkedin.com", "instagram": "instagram.com",
             "facebook": "facebook.com", "tiktok": "tiktok.com", "twitter": "x.com", "youtube": "youtube.com"}
PUBLIC_URL = URLValidator(schemes=["https"])
_MEDIA_SALT = "community_chat.socials.media.v1"

ERRORS = {
    "day_occupied": (409, "This account already has a post on that Melbourne day. Choose the next available slot. "
                          "Only use Emergency if the publisher explicitly requests an extra post."),
    "no_slot": (409, "No free daily slot in the next 180 days. Check the calendar."),
    "connection_conflict": (409, "Check your existing connection or contact MLAI to review the account."),
    "conflict": (409, "The schedule changed. Refresh and review this post before editing."),
    "invalid": (400, "Check the post, media, destination and time. Choose 10 minutes to 180 days ahead."),
    "unavailable": (503, "The scheduler is unavailable. Check the account connection."),
    "unverified": (503, "This change is unconfirmed. Check the queue before trying again."),
    "rate_limited": (429, "Too many requests. Check the schedule again in a minute."),
}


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
    readonly_post_ids: frozenset[str] = frozenset()
    self_service: bool = False

    @property
    def facebook_page_id(self):
        """Keep the entire actor pinned, but send only its Page component to Zernio."""
        match = re.fullmatch(r"(?:[0-9]+:page:)?([0-9]+)", self.actor)
        if not match:
            raise ZernioError("unavailable")
        return match[1]

    def selection_id(self, user):
        """Bind an external consent to this publisher and exact destination identity."""
        return _sign("socials-consent-v1", settings.COMMUNITY_CHAT_RELAY_URL,
                     str(user.community_chat_profile_id), self.profile, self.id, self.platform,
                     self.actor, self.organization_urn, self.owner, self.username, self.label)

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
        """Resolve a fresh client only for the verified identity."""
        client = ZernioClient(self.api_key)
        self.check_identity(client, client.get_account(self.id))
        return client

    def check_identity(self, client, account):
        """Verify the pinned account and active destination on connection and on every use."""
        if not (
            account.get("id") == self.id and account.get("platform") == self.platform
            and account.get("profileId") == self.profile and account.get("platformUserId") == self.actor
            and account.get("username") == self.username and account.get("status") == "connected"
            and account.get("platformStatus") == "active" and account.get("isActive") is True
            and account.get("isEnabled") is True and account.get("needsReconnection") is False
        ):
            raise ZernioError("unavailable")
        if self.self_service:
            if account.get("requestedScopeAreas") != ["posting"]:
                raise ZernioError("unavailable")
            if self.platform == "twitter":
                features = account.get("xCapabilities") or {}
                if not isinstance(features, dict) or features.get("analytics") or features.get("inbox"):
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


def _configured_destinations():
    """Validate the entire server configuration before filtering it by owner."""
    if not settings.SOCIALS_ENABLED:
        raise AdminError()
    try:
        rows = json.loads(settings.SOCIALS_ACCOUNTS)
        keys = json.loads(settings.SOCIALS_ZERNIO_KEYS)
        if not isinstance(rows, list) or len(rows) > MAX_CONFIGURED or not isinstance(keys, dict):
            raise AdminError()
        found, identities, owners = {}, set(), {}
        for row in rows:
            if not isinstance(row, dict):
                raise AdminError()
            account = _identifier(row["id"])
            platform = row["platform"]
            if account in found or platform not in PLATFORMS:
                raise AdminError()
            profile = _identifier(row["profile_id"])
            key = _text(keys[profile], 512)
            personal = row["owner"] != "mlai"
            if personal and platform in ("facebook", "tiktok", "youtube"):
                raise AdminError()
            owner = _uuid(row["owner"]) if personal else "mlai"
            # One private provider profile/key may never double as a shared grant.
            if owners.setdefault(key, owner) != owner:
                raise AdminError()
            # Legacy lists may never delegate a personal destination. Shared
            # accounts always follow the live MLAI roster, including new members.
            publishers = _ids(row.get("publishers", []))
            viewers = _ids(row.get("viewers", []))
            if personal and (publishers | viewers) - {owner}:
                raise AdminError()
            org = row.get("organization_urn")
            if platform == "linkedin" and not personal:
                if not isinstance(org, str) or not re.fullmatch(r"urn:li:organization:[0-9]+", org):
                    raise AdminError()
            elif org is not None:
                raise AdminError()
            imports = row.get("readonly_post_ids", [])
            if not isinstance(imports, list) or (imports and platform != "youtube"):
                raise AdminError()
            grant = Destination(account, platform, _text(row["label"], 100), profile,
                                _text(row["platform_user_id"], 255), _text(row["username"], 255),
                                owner, org, True, key,
                                frozenset(_identifier(value) for value in imports))
            identity = (platform, grant.actor, grant.organization_urn)
            if identity in identities:
                raise AdminError()
            identities.add(identity)
            found[account] = grant
        return found
    except (AttributeError, KeyError, TypeError, ValueError, CalendarError):
        raise AdminError() from None


def destinations_for(user):
    """Recheck the appointment before resolving any credentials, even for non-HTTP callers."""
    from .socials_personal import personal_destinations

    require_mlai_admin(user)
    configured = _configured_destinations()
    actor = str(user.community_chat_profile_id)
    grants = {k: g for k, g in configured.items() if g.owner in ("mlai", actor)}
    grants.update(personal_destinations(user, configured))
    return grants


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
    if not now + LEAD <= at <= now + HORIZON or at.microsecond:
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
        return midnight(first), midnight(last)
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


def _collaborators(value, grant):
    """Validate invitations separately from caption mentions and normalise handles."""
    if grant.platform != "instagram" or not isinstance(value, list) or not 1 <= len(value) <= 3:
        raise CalendarError()
    handles = [_text(name, 31).removeprefix("@").lower() for name in value]
    if (any(not re.fullmatch(r"[a-z0-9_](?:[a-z0-9_.]{0,28}[a-z0-9_])?", name)
            or ".." in name for name in handles)
            or len(set(handles)) != len(handles) or grant.username.removeprefix("@").lower() in handles):
        raise CalendarError()
    return handles


def _tags(value, grant, *, video):
    if grant.platform != "instagram" or not isinstance(value, list) or not 1 <= len(value) <= 20:
        raise CalendarError()
    result, names = [], set()
    for tag in value:
        if not isinstance(tag, dict) or set(tag) != ({"username"} if video else {"username", "x", "y"}):
            raise CalendarError()
        name, = _collaborators([tag["username"]], grant)
        if name in names or any(type(v) not in (int, float) or not 0 <= v <= 1
                                for k, v in tag.items() if k != "username"):
            raise CalendarError()
        names.add(name)
        result.append({**tag, "username": name})
    return result


def _reshare(value, grant):
    """Accept a published LinkedIn post reference, never a profile or a scheduled job ID."""
    if grant.platform != "linkedin" or not grant.organization_urn:
        raise CalendarError()
    reference = _text(value, 2048)
    if re.fullmatch(r"urn:li:(?:share|ugcPost|groupPost):[0-9]+(?:-[0-9]+)?", reference):
        return reference
    parsed = _https(reference)
    if (not _permalink(reference, "linkedin") or not re.fullmatch(
        r"/(?:feed/update/urn:li:(?:activity|share|ugcPost|groupPost):[0-9]+(?:-[0-9]+)?"
        r"|posts/[^/]*(?:activity|ugcPost|share|groupPost)-[0-9]+(?:-[a-zA-Z0-9_-]+)?)/?",
        unquote(parsed.path),
    )):
        raise CalendarError()
    return parsed._replace(query="").geturl()


def _media(post):
    """Return the effective (type, URL) pair, () for no attachment or None if unsupported."""
    leg = post["platforms"][0]
    media = leg.get("customMedia") or post.get("mediaItems") or []
    if not isinstance(media, list) or len(media) > 1:
        return None
    if not media:
        return ()
    item = media[0]
    if (isinstance(item, dict) and item.get("type") in ("image", "video")
            and isinstance(item.get("url"), str) and item["url"]):
        return item["type"], item["url"]
    return None


def _snapshot(grant, post, *, calendar_read=False):
    """Reject out-of-scope, mixed-target and unrecognised jobs before returning any text."""
    legs = post.get("platforms")
    owned = grant.owns(post)
    if not owned and not (calendar_read and post.get("id") in grant.readonly_post_ids):
        raise CalendarError("conflict")
    if not (post.get("profileId", "") in (None, grant.profile) and isinstance(legs, list)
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
    media = _media(post)
    details = {"media_type": media[0]} if media else {}
    metadata = post.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise CalendarError("conflict")
    if metadata.get("mlaiEmergency") is True:
        details["emergency"] = True
    supported = media is not None and (grant.platform not in ("instagram", "tiktok") or bool(media))
    try:
        if grant.platform == "youtube":
            title = _text(options.get("title"), 100)
            details["youtube_title"] = title
            supported = (bool(media) and media[0] == "video" and options.get("visibility") == "public"
                         and options.get("madeForKids") is False)
        if grant.platform == "tiktok" and options.get("description"):
            details["photo_description"] = _text(options["description"], 4000)
        if options.get("firstComment"):
            if grant.platform not in ("linkedin", "instagram", "facebook", "youtube"):
                raise CalendarError()
            details["first_comment"] = _text(options["firstComment"], 10000)
        if options.get("userTags"):
            details["user_tags"] = _tags(options["userTags"], grant, video=bool(media and media[0] == "video"))
        if options.get("collaborators"):
            details["collaborators"] = _collaborators(options["collaborators"], grant)
        if options.get("reshareUrl"):
            details["reshare_url"] = _reshare(options["reshareUrl"], grant)
            supported = supported and not media
    except CalendarError:
        supported = False
    # Zernio may publish successfully after Instagram silently removed a collaborator.
    # Expose only validated usernames, never the raw provider reason.
    if grant.platform == "instagram" and options.get("droppedCollaborators"):
        dropped = options["droppedCollaborators"]
        if isinstance(dropped, list):
            try:
                names = _collaborators([d.get("username") if isinstance(d, dict) else None for d in dropped], grant)
                details["dropped_collaborators"] = names
            except CalendarError:
                pass
        details["invitation_failed"] = True
        supported = False
    recycling = post.get("recycling") or {}
    editable = (
        owned and grant.can_publish and status == "scheduled" and actual == common
        and not (grant.platform == "twitter" and (options.get("threadItems") or options.get("article")))
        and not post.get("fromQueue") and not post.get("recycledFromPostId")
        and isinstance(recycling, dict) and not recycling.get("enabled") and not post.get("warnings")
        and supported
        and actual >= datetime.now(timezone.utc) + LEAD
    )
    if not owned:
        details["imported"] = True
    content = leg.get("customContent") or post.get("content")
    return {
        "id": _identifier(post.get("id")), "account_id": grant.id,
        "content": content if isinstance(content, str) else "",
        "status": status, "scheduled_for": _iso(actual), "can_edit": editable,
        # Optional display fields such as username differ between list and detail.
        "revision": _sign(post["id"], post.get("externalId"), _iso(_instant(post.get("updatedAt"))),
                          state, actual.isoformat(), content, media, leg.get("id"), target, options,
                          common.isoformat(), *((metadata,) if metadata else ())),
        "url": _permalink(leg.get("platformPostUrl"), grant.platform) if status == "published" else None,
        **details,
    }


def media_reference(row):
    """Identify a specific calendar attachment without disclosing its URL or revision."""
    return signing.Signer(salt=_MEDIA_SALT).sign_object(
        [row["account_id"], row["id"], _sign("media", row["revision"])])


def reuse_media(accounts, reference):
    """Resolve only unchanged, signed jobs on the caller's selected publisher accounts."""
    reference = _text(reference, 512)
    try:
        account_id, post_id, _ = signing.Signer(salt=_MEDIA_SALT).unsign_object(reference)
    except (signing.BadSignature, ValueError, TypeError):
        raise CalendarError() from None
    if account_id not in accounts:
        raise CalendarError()
    source = accounts[account_id]
    try:
        raw = source.client().get_post(post_id)
        row = _snapshot(source, raw)
        media = _media(raw)
        if (row["id"] != post_id or row["status"] not in ("scheduled", "published")
                or not media or not constant_time_compare(reference, media_reference(row))):
            raise CalendarError("conflict")
        return {media[0] + "_url": media[1]}
    except ZernioError:
        raise CalendarError("unavailable") from None


def _busy(grant, rows, **exclude):
    try:
        return occupied_days(rows, grant.id, _instant, **exclude)
    except (CalendarError, TypeError, ValueError, OverflowError):
        raise CalendarError("unavailable") from None


def next_slot(grant, *, client=None):
    """Search full local days in bounded pages without reserving or publishing anything."""
    if not grant.can_publish:
        raise AdminError()
    now = datetime.now(timezone.utc)
    day = now.astimezone(MELBOURNE).date()
    last = (now + HORIZON).astimezone(MELBOURNE).date()
    try:
        if client is None:
            client = grant.client()
        while day <= last:
            following = min(day + timedelta(days=42), last + timedelta(days=1))
            start, end = midnight(day), midnight(following)
            rows = client.list_posts(grant.id, _iso(start), _iso(end))
            target = first_free(grant.platform, _busy(grant, rows), start, end, datetime.now(timezone.utc))
            if target:
                return target
            day = following
    except ZernioError as exc:
        raise CalendarError("rate_limited" if exc.code == "rate_limited" else "unavailable") from None
    raise CalendarError("no_slot")


def slot_for(user, account_id):
    """Recommend an exact time for one authorised editor selection."""
    key = _identifier(account_id)
    grant = destinations_for(user).get(key)
    if not grant:
        raise AdminError()
    target = next_slot(grant)
    if destinations_for(user).get(key) != grant:
        raise AdminError()
    return {"scheduled_for": _iso(target), "melbourne_time": target.astimezone(MELBOURNE).isoformat()}


def check_day(grant, client, target, *, exclude_id=None, marker=None):
    """Count scheduled, in-flight, published and ambiguous jobs, regardless of publisher."""
    day = target.astimezone(MELBOURNE).date()
    rows = client.list_posts(grant.id, _iso(midnight(day)), _iso(midnight(day + timedelta(days=1))))
    if day in _busy(grant, rows, exclude_id=exclude_id, marker=marker):
        raise CalendarError("day_occupied")


@contextmanager
def day_claim(grant, target):
    """Serialize a fresh queue read and write across API workers for this destination/day."""
    day = target.astimezone(MELBOURNE).date()
    key = "socials:day:" + _sign(grant.platform, grant.id, day.isoformat())
    backend = caches["default"]
    token = uuid4().hex
    lock = None
    try:
        if isinstance(backend, RedisCache):
            # Use redis-py's owner-checked release, including across worker timeouts.
            name = backend.make_and_validate_key(key)
            lock = backend._cache.get_client(name, write=True).lock(name, timeout=180, blocking=False)
            acquired = lock.acquire()
        else:
            # The test/development cache is process-local.
            acquired = cache.add(key, token, timeout=180)
    except Exception:
        raise CalendarError("unavailable") from None
    if not acquired:
        raise CalendarError("conflict")
    try:
        yield
    except CalendarError as exc:
        if exc.code == "unverified":
            # An in-flight provider write could still appear. Let the lease expire.
            acquired = False
        raise
    finally:
        if acquired:
            try:
                if lock is not None:
                    lock.release()
                elif cache.get(key) == token:
                    cache.delete(key)
            except Exception:
                logger.warning("Socials day lease will expire automatically")


def _load(grant, start, end):
    account = {"id": grant.id, "label": grant.label, "platform": grant.platform,
               "owner": "mlai" if grant.owner == "mlai" else "personal",
               "can_publish": False, "available": False, "supports_video": True}
    posts = {}
    try:
        client = grant.client()
        rows = client.list_posts(grant.id, _iso(start), _iso(end))
        for raw in rows:
            if not grant.owns(raw) and raw.get("id") not in grant.readonly_post_ids:
                continue
            row = _snapshot(grant, raw, calendar_read=True)
            if start <= _instant(row["scheduled_for"]) < end:
                if row["id"] in posts and posts[row["id"]] != row:
                    raise CalendarError("conflict")
                posts[row["id"]] = row
        if grant.can_publish:
            slot = first_free(grant.platform, _busy(grant, rows), start, end, datetime.now(timezone.utc))
            account["next_available_slot"] = slot.astimezone(MELBOURNE).isoformat() if slot else None
        account.update(available=True, can_publish=grant.can_publish)
        if grant.platform in ("instagram", "tiktok"):
            account["username"] = grant.username.removeprefix("@")
        if grant.platform == "tiktok" and grant.can_publish:
            try:
                account["creator_nickname"], account["audiences"], _ = client.creator_limits(grant.id, video=False)
            except ZernioError:
                account["audiences"] = []  # Keep cancellation available during a creator lookup outage.
            try:
                name, audiences, maximum = client.creator_limits(grant.id, video=True)
                if account.setdefault("creator_nickname", name) != name:
                    account["audiences"] = []
                    raise ZernioError("unavailable")
                account.update(video_audiences=audiences, max_video_seconds=maximum)
            except ZernioError:
                account["video_audiences"] = []
        return account, list(posts.values())
    except (ZernioError, CalendarError, AttributeError, TypeError):
        # Do not turn a bad page, identity mismatch or outage into a blank healthy schedule.
        return account, []


def calendar(user, start, end, *, include_x=False, include_youtube=False, selection=None):
    """Read the effective times on every refresh, including changes made outside Chat."""
    grants = destinations_for(user)
    if selection is not None:
        grants = {k: g for k, g in grants.items() if g.can_publish and g.selection_id(user) in selection}
    # Older clients reject the entire response on an unknown network.
    if not include_youtube:
        grants = {k: g for k, g in grants.items() if g.platform != "youtube"}
    if not include_x:
        grants = {k: g for k, g in grants.items() if g.platform != "twitter"}
    if not grants and selection is not None:
        raise AdminError()
    start, end = _window(start, end)
    accounts, posts = [], []
    with ThreadPoolExecutor(max_workers=min(8, len(grants) or 1)) as pool:
        jobs = [pool.submit(_load, grant, start, end) for grant in grants.values()]
        for job in jobs:
            account, rows = job.result()
            accounts.append(account)
            posts.extend(rows)
    require_mlai_admin(user)
    return {"accounts": accounts, "posts": sorted(posts, key=lambda row: row["scheduled_for"]),
            "checked_at": _iso(datetime.now(timezone.utc))}


def _matches_created_media(expected, actual):
    if actual == expected:
        return True
    # On first use Zernio moves a completed upload to /media/ under the same object key.
    # Only accept that one-way change when confirming a create.
    if not expected:
        return False
    suffix = "mp4|mov" if expected[0] == "video" else "png|jpe?g"
    source = re.fullmatch(re.escape(MEDIA_CDN) + rf"/temp/([a-zA-Z0-9_-]+[.](?:{suffix}))", expected[1])
    return source is not None and actual == (expected[0], f"{MEDIA_CDN}/media/{source[1]}")


def _verify(grant, client, post_id, target, marker, content, media, expected_options, *, moving=False, emergency=False):
    try:
        raw = client.get_post(post_id)
        row = _snapshot(grant, raw)
        options = raw["platforms"][0].get("platformOptions") or {}
        if any(options.get(k) != v or type(options.get(k)) is not type(v) for k, v in expected_options.items()):
            raise CalendarError("unverified")
        # Absence matters too: replaying the request ID without a reshare or invitation
        # must not confirm a job which still includes the original attachment or audience.
        if any(options.get(k) and k not in expected_options for k in (
            "firstComment", "userTags", "collaborators", "reshareUrl", "contentType", "trialParams", "draft",
            "brandPartnerPromote", "musicSoundInfo", "isAdsOnly", "videoMadeWithAi", "isPaidPartnership",
        )):
            raise CalendarError("unverified")
        if (row["id"] == post_id and raw["externalId"] == marker and row["can_edit"]
                and row.get("emergency", False) is emergency
                and _instant(row["scheduled_for"]) == target and not raw.get("warnings")
                and row["content"] == content
                and (_media(raw) == media if moving else _matches_created_media(media, _media(raw)))):
            return {"confirmed": True, "post": row}
    except (CalendarError, ZernioError, AttributeError, TypeError):
        pass
    raise CalendarError("unverified")


def prepare(grant, data, *, preview=False):
    """Apply the identical option, time and media rules before approval and creation."""
    target = _when(data.get("scheduled_for"))
    if type(data.get("emergency", False)) is not bool:
        raise CalendarError()
    allowed = {"account_id", "scheduled_for", "request_id", "content", "image_url", "video_url", "emergency"}
    if grant.platform == "youtube":
        allowed.add("youtube_title")
    if grant.platform == "instagram":
        allowed.update(("collaborators", "user_tags"))
    if grant.platform in ("linkedin", "instagram", "facebook", "youtube"):
        allowed.add("first_comment")
    if grant.organization_urn:
        allowed.add("reshare_url")
    if grant.platform == "tiktok":
        allowed.update(("consent", "own_brand", "audience"))
        if "video_url" in data:
            allowed.add("duration_seconds")
        elif "image_url" in data:
            allowed.add("photo_description")
    # A typo in a media or destination option must not silently create a plain text job.
    if data.keys() - allowed or len(data.keys() & {"image_url", "video_url", "reshare_url"}) > 1:
        raise CalendarError()
    image = _text(data["image_url"], 2048) if "image_url" in data else None
    video = _text(data["video_url"], 2048) if "video_url" in data else None
    images = (".jpg", ".jpeg", ".png")
    videos = (".mp4", ".mov")
    if grant.platform in ("twitter", "tiktok"):
        images += (".webp",)
    if grant.platform in ("facebook", "linkedin", "twitter"):
        images += (".gif",)
    if grant.platform == "facebook":
        images += (".bmp", ".tif", ".tiff", ".webp")
    if grant.platform in ("youtube", "tiktok"):
        videos += (".webm",)
    if grant.platform in ("youtube", "linkedin"):
        videos += (".avi",)
    if grant.platform == "youtube":
        videos += (".wmv", ".flv", ".3gp")
    if any(ch in (image or "") + (video or "") for ch in ("?", "#", "\\")):
        raise CalendarError()
    if image and not _https(image).path.lower().endswith(images):
        raise CalendarError()
    if video and not _https(video).path.lower().endswith(videos):
        raise CalendarError()
    media = ("video", video) if video else ("image", image) if image else ()
    if not media and grant.platform in ("instagram", "tiktok"):
        raise CalendarError()
    collaborators = _collaborators(data["collaborators"], grant) if "collaborators" in data else None
    reshare = _reshare(data["reshare_url"], grant) if "reshare_url" in data else None
    limit = {"youtube": 5000, "instagram": 2200, "twitter": 280, "tiktok": 2200 if video else 90}.get(grant.platform, 3000)
    content = "" if reshare and data.get("content", "") == "" else _text(data.get("content"), limit)
    expected_options = {}
    if collaborators:
        expected_options["collaborators"] = collaborators
    if reshare:
        expected_options["reshareUrl"] = reshare
    if grant.platform == "youtube":
        if not video or "<" in content or ">" in content:
            raise CalendarError()
        expected_options = youtube_options(data.get("youtube_title"))
    if "first_comment" in data:
        limit = {"linkedin": 1000, "youtube": 10000, "instagram": 2200, "facebook": 8000}[grant.platform]
        expected_options["firstComment"] = _text(data["first_comment"], limit)
    if "user_tags" in data:
        expected_options["userTags"] = _tags(data["user_tags"], grant, video=bool(video))
    if grant.platform == "tiktok":
        duration = data.get("duration_seconds")
        if ((not preview and data.get("consent") is not True) or not isinstance(data.get("own_brand"), bool)
                or not isinstance(data.get("audience"), str) or not data["audience"]
                or (video and (type(duration) not in (int, float) or not 0 < duration < float("inf")))
                or (image and ("#" in content or "://" in content))):
            raise CalendarError()
        description = _text(data["photo_description"], 4000) if "photo_description" in data else None
        expected_options = tiktok_options(content, data["audience"], data["own_brand"], video=bool(video),
                                          photo_description=description)
    marker = grant.marker(_uuid(data.get("request_id")))
    return target, content, media, expected_options, marker


def _create(user, grant, data, *, before_create=None, claim_create=None):
    target, content, media, expected_options, marker = prepare(grant, data)
    client = grant.client()
    # Stable request IDs protect retries beyond the provider's short idempotency window.
    existing = client.find_posts(grant.id, marker)
    emergency = data.get("emergency", False)

    def recheck():
        require_mlai_admin(user)
        if before_create is not None:
            before_create()

    recheck()
    if len(existing) > 1:
        raise CalendarError("conflict")
    if existing:
        # An identical retry must confirm its original job even on an occupied day.
        return _verify(grant, client, existing[0].get("id"), target, marker, content, media,
                       expected_options, emergency=emergency)
    with day_claim(grant, target):
        if not emergency:
            check_day(grant, client, target)
            recheck()
        _when(data["scheduled_for"])
        if claim_create is not None:
            claim_create()
        try:
            result = client.create_post(
                account_id=grant.id, platform=grant.platform, content=content, emergency=emergency,
                image_url=media[1] if media and media[0] == "image" else None,
                youtube_title=data.get("youtube_title"), photo_description=expected_options.get("description"),
                video_url=media[1] if media and media[0] == "video" else None, duration_seconds=data.get("duration_seconds"),
                collaborators=expected_options.get("collaborators"), reshare_url=expected_options.get("reshareUrl"),
                first_comment=expected_options.get("firstComment"), user_tags=expected_options.get("userTags"),
                organization_urn=grant.organization_urn, scheduled_for=_iso(target),
                external_id=marker, idempotency_key=marker,
                page_id=grant.facebook_page_id if grant.platform == "facebook" else None,
                audience=data.get("audience"), consent=data.get("consent"), own_brand=data.get("own_brand"),
            )
        except ZernioError as exc:
            if exc.code in ("invalid", "unauthorized", "rate_limited", "conflict", "limits_unavailable"):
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
        return _verify(grant, client, result.get("id"), target, marker, content, media, expected_options, emergency=emergency)


def _change(user, grant, post_id, data, cancel):
    allowed = {"account_id", "revision"} if cancel else {"account_id", "revision", "scheduled_for", "emergency"}
    if data.keys() - allowed or type(data.get("emergency", False)) is not bool:
        raise CalendarError()
    client = grant.client()
    raw = client.get_post(post_id)
    before = _snapshot(grant, raw)
    if (before["id"] != post_id or not before["can_edit"]
            or not constant_time_compare(before["revision"], _text(data.get("revision"), 128))):
        raise CalendarError("conflict")

    require_mlai_admin(user)

    def claim_revision():
        if not cache.add("socials:edit:" + before["revision"], True, timeout=60):
            raise CalendarError("conflict")

    if cancel:
        claim_revision()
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
    target = _when(data.get("scheduled_for"))
    emergency = data.get("emergency", False)
    metadata = None
    if emergency != before.get("emergency", False):
        metadata = {**(raw.get("metadata") or {}), "mlaiEmergency": emergency}
    with day_claim(grant, target):
        if not emergency:
            check_day(grant, client, target, exclude_id=post_id)
            require_mlai_admin(user)
        _when(data["scheduled_for"])
        claim_revision()
        try:
            result = client.reschedule_post(post_id, _iso(target), metadata=metadata)
            if result.get("warnings"):
                raise CalendarError("unverified")
        except ZernioError as exc:
            if exc.code in ("invalid", "conflict", "not_found", "rate_limited", "unauthorized"):
                raise
        return _verify(grant, client, post_id, target, raw["externalId"], before["content"], _media(raw),
                       raw["platforms"][0].get("platformOptions") or {}, moving=True, emergency=emergency)


def write(user, data, *, post_id=None, cancel=False, selection=None, before_create=None, claim_create=None):
    """Authenticate the destination again on every write and verify provider state."""
    if not isinstance(data, dict):
        raise CalendarError()
    grant = destinations_for(user).get(_identifier(data.get("account_id")))
    if not grant or not grant.can_publish or (selection is not None and grant.selection_id(user) not in selection):
        raise AdminError()
    action = "create" if post_id is None else "cancel" if cancel else "move"
    outcome = "unverified"
    try:
        if post_id is None:
            result = _create(user, grant, data, before_create=before_create, claim_create=claim_create)
        else:
            result = _change(user, grant, _identifier(post_id), data, cancel)
        outcome = "confirmed"
        return result
    except ZernioError as exc:
        outcome = exc.code
        code = {"not_found": "conflict", "conflict": "conflict", "invalid": "invalid",
                "rate_limited": "rate_limited"}.get(exc.code, "unavailable")
        raise CalendarError(code) from None
    except (AdminError, CalendarError) as exc:
        outcome = exc.code
        raise
    finally:
        logger.info("socials.%s actor=%s account=%s outcome=%s emergency=%s", action, user.pk,
                    _sign(grant.id)[:12], outcome, data.get("emergency") is True)
