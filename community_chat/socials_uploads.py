"""Authorise direct MP4 uploads without proxying video bytes through the API."""

import re

from django.core import signing

from .admin_access import AdminError, require_mlai_admin
from .socials import CalendarError, _identifier, _sign, _uuid, destinations_for
from .socials_zernio import ZernioError

_MAX_BYTES = 500 * 1024 * 1024
_STORAGE = "https://late-media.613d73a46130ed0083c059a837d6511b.r2.cloudflarestorage.com"
_CDN = "https://media.zernio.com"
_SALT = "community_chat.socials.upload.v1"


def _publisher(user, data):
    require_mlai_admin(user)
    if not isinstance(data, dict):
        raise CalendarError()
    grant = destinations_for(user).get(_identifier(data.get("account_id")))
    if not grant or not grant.can_publish:
        raise AdminError()
    return grant


def _binding(user, grant):
    return _sign(_SALT, str(user.community_chat_profile_id), grant.id, grant.actor,
                 grant.profile, grant.owner, grant.platform, grant.organization_urn)


def _provider_error(exc):
    return CalendarError("rate_limited" if exc.code == "rate_limited" else "unavailable")


def begin(user, data):
    """Issue one signed PUT, binding its completion to the publisher and account."""
    grant = _publisher(user, data)
    size = data.get("size_bytes")
    if type(size) is not int or not 0 < size <= _MAX_BYTES:
        raise CalendarError()
    binding = _binding(user, grant)
    key = _sign(binding, _uuid(data.get("request_id")), size)
    try:
        result = grant.client()._request(
            "POST", "/media/uploads", key=key,
            body={"filename": "social.mp4", "contentType": "video/mp4", "size": size},
        )
    except ZernioError as exc:
        raise _provider_error(exc) from None
    upload_id, put, url = result.get("id"), result.get("uploadUrl"), result.get("url")
    if not (isinstance(upload_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,255}", upload_id)
            and isinstance(url, str) and re.fullmatch(re.escape(_CDN) + r"/temp/[a-zA-Z0-9_-]+[.]mp4", url)
            and isinstance(put, str) and put.startswith(_STORAGE + url[len(_CDN):] + "?")
            and 0 < len(put) < 8192 and "#" not in put):
        raise CalendarError("unavailable")
    token = signing.dumps([binding, upload_id, url], salt=_SALT)
    return {"upload_url": put, "upload_token": token}


def complete(user, data):
    """Check the provider receipt against the exact upload issued for this actor."""
    grant = _publisher(user, data)
    token = data.get("upload_token")
    if not isinstance(token, str) or len(token) > 2048:
        raise CalendarError()
    try:
        binding, upload_id, url = signing.loads(token, salt=_SALT, max_age=3600)
    except (signing.BadSignature, ValueError, TypeError):
        raise CalendarError() from None
    if binding != _binding(user, grant):
        raise AdminError()
    try:
        result = grant.client()._request(
            "POST", f"/media/uploads/{upload_id}/complete", expected_id=upload_id,
        )
    except ZernioError as exc:
        raise _provider_error(exc) from None
    if result.get("status") != "completed" or result.get("url") != url:
        raise CalendarError("unavailable")
    return {"video_url": url}
