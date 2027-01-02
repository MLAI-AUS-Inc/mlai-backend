"""Small Zernio v2 client for the Socials pilot.

The caller authorises the account and post, checks revisions and verifies
writes by reading them back. Never retry a write implicitly here.
"""

import json
import re
from datetime import datetime, timedelta, timezone
from time import monotonic

import requests

_BASE = "https://api.zernio.com/v2"
MEDIA_CDN = "https://media.zernio.com"
TEMP_MP4 = re.compile(re.escape(MEDIA_CDN) + r"/temp/([a-zA-Z0-9_-]+[.]mp4)")
_MAX_BYTES = 2 * 1024 * 1024
_MAX_PAGES = 10
_ERRORS = {
    400: "invalid", 401: "unauthorized", 403: "unauthorized", 404: "not_found",
    408: "timeout", 409: "conflict", 412: "conflict", 422: "invalid",
    429: "rate_limited", 504: "timeout",
}


class ZernioError(Exception):
    """A safe error code, without provider text, post data or credentials."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _resource_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,255}", value):
        raise ZernioError("invalid")
    return value


def _future(value: str) -> str:
    # Zernio publishes immediately if a scheduled time is in the past.
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ZernioError("invalid") from None
    if when.tzinfo is None or when <= datetime.now(timezone.utc) + timedelta(minutes=1):
        raise ZernioError("invalid")
    return value


def youtube_options(title: str) -> dict:
    """The Socials YouTube workflow only publishes public, general-audience videos."""
    if (not isinstance(title, str) or not title.strip() or len(title) > 100
            or any(ord(ch) < 32 or ch in "<>" for ch in title)):
        raise ZernioError("invalid")
    return {"title": title.strip(), "visibility": "public", "madeForKids": False}


def tiktok_options(content: str, audience: str, own_brand: bool, *, video: bool, photo_description: str | None = None) -> dict:
    """Use the same privacy, disclosure and interaction settings for writes and verification."""
    options = {
        "privacyLevel": audience, "allowComment": False,
        "commercialContentType": "brand_organic" if own_brand else "none",
        "contentPreviewConfirmed": True, "expressConsentGiven": True,
    }
    if video:
        options.update(allowDuet=False, allowStitch=False)
    else:
        options.update(autoAddMusic=False, description=photo_description or content)
    return options


class ZernioClient:
    """Access only the v2 scheduling endpoints using a server-held API key."""

    def __init__(self, api_key: str):
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ZernioError("unauthorized")
        self._key = api_key

    def _request(self, method, path, *, params=None, body=None, key=None, expected_id=None):
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        if key is not None:
            headers["Idempotency-Key"] = key
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.request(
                    method, _BASE + path, params=params, json=body, headers=headers,
                    timeout=(2, 6), stream=True, allow_redirects=False,
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise ZernioError(_ERRORS.get(response.status_code, "unavailable"))
                    data = bytearray()
                    for chunk in response.iter_content(65536):
                        if len(data) + len(chunk) > _MAX_BYTES:
                            raise ZernioError("incomplete")
                        data.extend(chunk)
            result = json.loads(data)
        except requests.Timeout:
            raise ZernioError("timeout") from None
        except requests.RequestException:
            raise ZernioError("unavailable") from None
        except (ValueError, RecursionError):
            raise ZernioError("incomplete") from None
        # Connection resources have an error field even on success. Failed
        # attempts are terminal resources too, with no authority to publish.
        connection = path == "/connections" or path.startswith("/connections/")
        if not isinstance(result, dict) or ("error" in result and not (
            connection and (result["error"] is None or result.get("status") == "failed")
        )):
            raise ZernioError("incomplete")
        if expected_id is not None and result.get("id") != expected_id:
            raise ZernioError("incomplete")
        return result

    def create_personal_profile(self, external_id: str) -> dict:
        """Retry a profile create by owner, including after a lost response."""
        try:
            return self._request("POST", "/profiles", key=external_id, body={
                "name": "MLAI Personal " + external_id[-16:], "externalId": external_id,
                "timezone": "Australia/Melbourne",
            })
        except ZernioError as exc:
            if exc.code != "conflict":
                raise
        rows = self._pages("/profiles", {"externalId": external_id, "limit": 2})
        if len(rows) != 1 or rows[0].get("externalId") != external_id:
            raise ZernioError("conflict")
        return rows[0]

    def has_account(self, profile: str, platform: str) -> bool:
        """Include disabled and over-limit identities when checking a private slot."""
        return bool(self._pages("/accounts", {
            "profileId": _resource_id(profile), "platform": platform,
            "includeOverLimit": "true", "excludeHidden": "false", "limit": 10,
        }))

    def connect_personal(self, profile: str, platform: str) -> dict:
        """Open only a new single-identity login, never re-enable an existing token."""
        if self.has_account(profile, platform):
            raise ZernioError("conflict")
        body = {"platform": platform, "profileId": profile, "scopes": ["posting"],
                "hostedSelection": True, "singleSelection": True, "welcome": True,
                "brandName": "MLAI Socials"}
        if platform == "instagram":
            body.update(loginMethod="instagram_login", forceReauth=True)
        return self._request("POST", "/connections", body=body)

    def get_connection(self, connection_id: str) -> dict:
        """Check a server-recorded login. Never trust client-supplied callback data."""
        return self._request("GET", f"/connections/{_resource_id(connection_id)}", expected_id=connection_id)

    def account_health(self, account_id: str) -> dict:
        """Retrieve the provider's granted posting capability for a new login."""
        return self._request("GET", f"/accounts/{_resource_id(account_id)}/health", expected_id=account_id)

    def get_account(self, account_id: str) -> dict:
        """Return a single connection, including metadata for identity checks."""
        return self._request(
            "GET", f"/accounts/{_resource_id(account_id)}",
            params={"include": "metadata"}, expected_id=account_id,
        )

    def linkedin_mention(self, account_id: str, url: str) -> dict:
        """Resolve only a supplied public LinkedIn profile through this account."""
        if not re.fullmatch(r"https://www\.linkedin\.com/(?:in|company)/[A-Za-z0-9_-]+/?", url):
            raise ZernioError("invalid")
        return self._request("GET", f"/accounts/{_resource_id(account_id)}/profile-lookups",
                             params={"url": url})

    def get_post(self, post_id: str) -> dict:
        """Read the provider's current job and destination-specific settings."""
        return self._request(
            "GET", f"/posts/{_resource_id(post_id)}",
            params={"include": "platformOptions,metadata"}, expected_id=post_id,
        )

    def list_posts(self, account_id: str, from_date: str, to_date: str) -> list[dict]:
        """List all states for one account in an ISO-8601 date-time window."""
        return self._post_pages(account_id, fromDate=from_date, toDate=to_date)

    def find_posts(self, account_id: str, external_id: str) -> list[dict]:
        """Find potential matches after a create whose result was uncertain."""
        if not external_id:
            raise ZernioError("invalid")
        return self._post_pages(account_id, externalId=external_id)

    def default_destination(self, account_id: str) -> dict:
        """Require exactly one default Page or member, across all destination pages."""
        rows = self._pages(f"/accounts/{_resource_id(account_id)}/destinations", {"limit": 100})
        defaults = [row for row in rows if row.get("isDefault") is True]
        if len(defaults) != 1:
            raise ZernioError("unavailable")
        return defaults[0]

    def _tiktok_limits(self, account_id, media_type):
        data = self._request("GET", f"/accounts/{_resource_id(account_id)}/publishing-limits",
                             params={"mediaType": media_type})
        levels = data.get("privacyLevels")
        if data.get("platform") != "tiktok" or not isinstance(levels, list):
            raise ZernioError("unavailable")
        known = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")
        audiences = [name for name in known if any(isinstance(x, dict) and x.get("value") == name for x in levels)]
        creator = data.get("creator")
        name = creator.get("nickname") if isinstance(creator, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > 255 or "://" in name:
            raise ZernioError("unavailable")
        return (audiences if data.get("canPostMore") is True else []), data.get("postingLimits"), name

    def creator_limits(self, account_id: str, *, video: bool):
        """Return the current TikTok creator, allowed audiences and maximum clip duration."""
        audiences, limits, nickname = self._tiktok_limits(account_id, "video" if video else "photo")
        maximum = limits.get("maxVideoDurationSec") if isinstance(limits, dict) else None
        if video and (type(maximum) not in (int, float) or not 0 < maximum < float("inf")):
            raise ZernioError("unavailable")
        return nickname, audiences, maximum if video else None

    def photo_audiences(self, account_id: str) -> list[str]:
        """Read the TikTok creator's current photo audience choices."""
        return self.creator_limits(account_id, video=False)[1]

    def video_limits(self, account_id: str) -> tuple[list[str], float]:
        """Require current TikTok video privacy choices and a finite duration limit."""
        _, audiences, maximum = self.creator_limits(account_id, video=True)
        return audiences, maximum

    def _post_pages(self, account_id, **filters):
        params = {
            "accountId": _resource_id(account_id), "limit": 100,
            "include": "platformOptions,metadata", **filters,
        }
        return self._pages("/posts", params)

    def _pages(self, path, params):
        results = []
        seen = set()
        deadline = monotonic() + 12
        for _ in range(_MAX_PAGES):
            if monotonic() >= deadline:
                raise ZernioError("timeout")
            page = self._request("GET", path, params=params)
            rows, pagination = page.get("data"), page.get("pagination")
            if (not isinstance(rows, list) or not isinstance(pagination, dict)
                    or len(rows) > params["limit"] or not all(isinstance(row, dict) for row in rows)):
                raise ZernioError("incomplete")
            results.extend(rows)
            # A filtered page can be empty while there are still matches ahead.
            more, cursor = pagination.get("hasMore"), pagination.get("nextCursor")
            if more is False and cursor is None:
                return results
            if (more is not True or not isinstance(cursor, str) or not cursor
                    or len(cursor) > 8192 or cursor in seen):
                raise ZernioError("incomplete")
            seen.add(cursor)
            params = {**params, "cursor": cursor}
        raise ZernioError("incomplete")

    def create_post(
        self, *, account_id: str, platform: str, content: str, scheduled_for: str,
        external_id: str, idempotency_key: str, image_url: str | None = None,
        organization_urn: str | None = None, page_id: str | None = None,
        audience: str | None = None, consent: bool = False, own_brand: bool | None = None,
        video_url: str | None = None, duration_seconds: float | None = None,
        youtube_title: str | None = None, photo_description: str | None = None,
        first_comment: str | None = None, user_tags: list[dict] | None = None,
        collaborators: list[str] | None = None, reshare_url: str | None = None, emergency: bool = False,
    ) -> dict:
        """Create one scheduled single-destination post."""
        if (platform not in ("linkedin", "instagram", "facebook", "tiktok", "twitter", "youtube")
                or (platform == "youtube" and not video_url)
                or (photo_description is not None and (platform != "tiktok" or not image_url))
                or (youtube_title is not None and platform != "youtube")
                or (platform in ("instagram", "tiktok") and not (image_url or video_url))
                or (image_url and video_url)
                or ((collaborators or user_tags) and platform != "instagram")
                or (first_comment and platform not in ("linkedin", "instagram", "facebook", "youtube"))
                or (reshare_url and (not organization_urn or video_url or image_url))
                or (duration_seconds is not None and (platform != "tiktok" or not video_url))
                or not isinstance(external_id, str) or not 1 <= len(external_id) <= 255
                or not isinstance(idempotency_key, str) or not re.fullmatch(r"[!-~]{1,255}", idempotency_key)):
            raise ZernioError("invalid")
        target = {"platform": platform, "accountId": _resource_id(account_id)}
        if platform == "youtube":
            target["platformOptions"] = youtube_options(youtube_title)
        if platform == "facebook":
            if not page_id or not page_id.isdecimal():
                raise ZernioError("invalid")
            target["platformOptions"] = {"pageId": page_id}
        if platform == "tiktok":
            if consent is not True or not audience or not isinstance(own_brand, bool):
                raise ZernioError("invalid")
            try:
                _, audiences, maximum = self.creator_limits(account_id, video=bool(video_url))
            except ZernioError as exc:
                if exc.code in ("unauthorized", "rate_limited", "invalid"):
                    raise
                # The posting-limits GET failed before any POST. No ambiguous write.
                raise ZernioError("limits_unavailable") from None
            if video_url and (type(duration_seconds) not in (int, float) or not 0 < duration_seconds <= maximum):
                raise ZernioError("invalid")
            if audience not in audiences:
                raise ZernioError("invalid")
            target["platformOptions"] = tiktok_options(content, audience, own_brand, video=bool(video_url),
                                                       photo_description=photo_description)
        if collaborators:
            target["platformOptions"] = {"collaborators": collaborators}
        if organization_urn is not None:
            if platform != "linkedin" or not re.fullmatch(r"urn:li:organization:[0-9]+", organization_urn):
                raise ZernioError("invalid")
            target["platformOptions"] = {"organizationUrn": organization_urn}
            if reshare_url:
                target["platformOptions"]["reshareUrl"] = reshare_url
        if user_tags:
            target.setdefault("platformOptions", {})["userTags"] = user_tags
        if first_comment:
            target.setdefault("platformOptions", {})["firstComment"] = first_comment
        body = {
            "platforms": [target], "externalId": external_id,
            "scheduledFor": _future(scheduled_for), "timezone": "Australia/Melbourne",
        }
        if emergency is True:
            body["metadata"] = {"mlaiEmergency": True}
        if content or not reshare_url:
            body["content"] = content
        if image_url:
            body["mediaItems"] = [{"type": "image", "url": image_url}]
        if video_url:
            body["mediaItems"] = [{"type": "video", "url": video_url}]
        post = self._request("POST", "/posts", body=body, key=idempotency_key)
        if not isinstance(post.get("id"), str) or not post["id"]:
            raise ZernioError("incomplete")
        return post

    def reschedule_post(self, post_id: str, scheduled_for: str, *, metadata: dict | None = None) -> dict:
        """Move an existing job without replacing its destinations or content."""
        body = {"scheduledFor": _future(scheduled_for)}
        if metadata is not None:
            body["metadata"] = metadata
        return self._request(
            "PATCH", f"/posts/{_resource_id(post_id)}",
            body=body, expected_id=post_id,
        )

    def cancel_post(self, post_id: str) -> None:
        """Remove the queued job and require explicit deletion of the same ID."""
        receipt = self._request("DELETE", f"/posts/{_resource_id(post_id)}", expected_id=post_id)
        if receipt.get("deleted") is not True:
            raise ZernioError("incomplete")
