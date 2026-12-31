"""Upload only inspected bytes to the existing pinned Zernio object store."""
import logging
import re

import requests
from django.core.cache import cache
from django.views.decorators.debug import sensitive_variables

from . import socials, socials_uploads
from .admin_access import AdminError
from .socials_media_bytes import inspect_media
from .socials_zernio import MEDIA_CDN, ZernioError

logger = logging.getLogger(__name__)
_EXT = {"image/jpeg": "jpg", "image/png": "png", "video/mp4": "mp4", "video/quicktime": "mov"}
TTL = 3600


def extension(mime):
    """Return the file extension for an inspected output type."""
    return _EXT[mime]


def describe(media):
    """An approval can describe an attachment without disclosing its storage URL."""
    return {"mimeType": media.mime, "bytes": media.size, "sha256": media.sha256,
            "width": media.width, "height": media.height, "durationSeconds": media.duration,
            "conversion": media.conversion}


@sensitive_variables()
def _upload(client, media, key, recheck):
    extension = _EXT[media.mime]
    ticket = client._request("POST", "/media/uploads", key=key, body={
        "filename": "social." + extension, "size": media.size, "contentType": media.mime,
    })
    upload_id, put, url = ticket.get("id"), ticket.get("uploadUrl"), ticket.get("url")
    suffix = "jpe?g" if extension == "jpg" else extension
    if not (isinstance(upload_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,255}", upload_id)
            and isinstance(url, str) and re.fullmatch(
                re.escape(MEDIA_CDN) + r"/temp/[a-zA-Z0-9_-]+[.]" + suffix, url)
            and isinstance(put, str) and re.fullmatch(r"[!-~]{1,8192}", put)
            and "#" not in put and "\\" not in put
            and put.startswith(socials_uploads._STORAGE + url[len(MEDIA_CDN):] + "?")
            and put.partition("?")[2]):
        raise socials.CalendarError("unavailable")
    recheck()
    media.file.seek(0)
    with requests.Session() as session:
        session.trust_env = False
        with session.put(put, data=media.file, headers={"Content-Type": media.mime},
                         timeout=(4, 30), stream=True, allow_redirects=False) as response:
            if response.status_code not in (200, 201, 204):
                raise socials.CalendarError("unavailable")
    recheck()
    receipt = client._request("POST", f"/media/uploads/{upload_id}/complete", expected_id=upload_id)
    if (receipt.get("status") != "completed" or receipt.get("url") != url
            or receipt.get("size", media.size) != media.size
            or receipt.get("contentType", media.mime) != media.mime):
        raise socials.CalendarError("unavailable")
    return url


def publish(user, grant, request_id, media, recheck, *, scope):
    """Replays return the same completed URL, never a caller-supplied object key."""
    identity = grant.selection_id(user)
    attempt = socials._sign("upload-v2", scope, identity, socials._uuid(request_id))
    key = "social-upload:" + attempt
    fingerprint = socials._sign(describe(media))
    recheck()
    if not cache.add(key, fingerprint, timeout=86400) and cache.get(key) != fingerprint:
        raise socials.CalendarError("conflict")
    ref = "up_" + socials._sign(attempt, fingerprint)
    record = cache.get("social-media:" + ref)
    if record:
        return ref, record
    # A second worker must not overwrite the same object while completion is in flight.
    if not cache.add(key + ":started", True, timeout=180):
        raise socials.CalendarError("unverified")
    try:
        url = _upload(grant.client(), media, socials._sign(attempt, fingerprint), recheck)
    except ZernioError as exc:
        raise socials_uploads._provider_error(exc) from None
    except requests.RequestException:
        raise socials.CalendarError("unavailable") from None
    recheck()
    record = {"scope": scope, "identity": identity, "url": url, "media": describe(media)}
    cache.add("social-media:" + ref, record, timeout=TTL)
    if cache.get("social-media:" + ref) != record:
        raise socials.CalendarError("unverified")
    logger.info("socials.upload actor=%s account=%s type=%s bytes=%s", user.pk,
                socials._sign(grant.id)[:12], media.mime, media.size)
    return ref, record


def resolve(user, grant, scope, ref):
    """An opaque upload reference is usable only by this grant and exact destination."""
    if not isinstance(ref, str) or not re.fullmatch(r"up_[0-9a-f]{64}", ref):
        raise socials.CalendarError()
    record = cache.get("social-media:" + ref)
    if not record or record["scope"] != scope or record["identity"] != grant.selection_id(user):
        raise socials.CalendarError("conflict")
    return record


def image(user, data, *, verified):
    """Authenticated Chat multipart route. The only URL returned is the completed CDN image."""
    if (set(data) != {"account_id", "request_id", "file"}
            or any(len(data.getlist(k)) != 1 for k in data)):
        raise socials.CalendarError()
    grant = socials_uploads._publisher(user, data)
    file = data["file"]
    mime = getattr(file, "content_type", None)
    if not mime or not mime.startswith("image/"):
        raise socials.CalendarError()
    media = inspect_media(file, mime, grant.platform, size=file.size,
                          organization=bool(grant.organization_urn))

    def recheck():
        if not verified() or socials_uploads._publisher(user, data).selection_id(user) != grant.selection_id(user):
            raise AdminError()

    _, record = publish(user, grant, data["request_id"], media, recheck, scope="admin")
    return {"image_url": record["url"], "conversion": media.conversion}
