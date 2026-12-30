"""Temporary: start a Wrapped from one uploaded selfie, with no camera check.

The member uploads a JPEG or PNG on the Wrapped screen. It is checked and
re-encoded in memory, then goes to media-intel's disposable photo match
exactly as the live camera check's verified frame does (``wrapped.start``):
the same Australian destination checks, discard confirmation, matching, show
start, attempt limit and attendance check. Nothing here writes the photo to
the database, a bucket, a worker queue or a temporary file.

Without the camera check nothing shows the photo is of the member, so anyone
signed in could upload another person's photo and get that person's Wrapped.
That risk was accepted for this temporary path. It is gated on
``COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED``, independent of
``COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED``, so the camera check comes
back by flipping those two settings. See ``docs/community-chat-wrapped.md``.
"""

import io
import sys

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.uploadhandler import MemoryFileUploadHandler
from django.views.decorators.debug import sensitive_variables

from . import media_intel_shows, wrapped, wrapped_attendance, wrapped_capture

CONTENT_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png"}
# Checked from the header, before any pixel is decoded.
MAX_SIDE = 4096
MIN_SIDE = 64
# Room for the form fields and multipart boundaries around the photo.
MAX_BODY = wrapped.MAX_PHOTO_BYTES + 64 * 1024
FIELDS = {"consent_version", "consent_photo_match"}
# Recorded on the request's start event, so the audit trail shows no camera check ran.
EVENT_DETAIL = {"via": "photo_upload"}
CONSENT_VERSION = wrapped.UPLOAD_CONSENT_VERSION
UNAVAILABLE = "Photo upload is temporarily unavailable. Please try again later."
CAMERA_INSTEAD = "Photo upload is closed while the camera check is open. Use the camera check instead."


def switched_on():
    return bool(getattr(settings, "COMMUNITY_CHAT_WRAPPED_PHOTO_UPLOAD_ENABLED", False)
                and wrapped.enabled() and wrapped.maker.enabled() and media_intel_shows.approved_matcher())


def enabled():
    """Open only while the camera check is not: the camera check wins when both are switched on."""
    return switched_on() and not wrapped_capture.enabled()


def _has_check_in(user):
    return bool(wrapped_attendance.attendance(user, wrapped.year()))


def eligible(user):
    return enabled() and _has_check_in(user)


def authorise_commit(user, row, previous):
    """Check again under the member lock: nothing changed the request while the photo was matched."""
    if wrapped_capture._version(row) != previous or not wrapped.available(user, row) or not eligible(user):
        raise wrapped.WrappedError(
            "request_changed", "Your Wrapped changed while we checked your photo. Refresh and try again.", 409,
        )


class InMemoryUploadHandler(MemoryFileUploadHandler):
    """Hold the photo in memory whatever its size; the view caps the body first."""

    def handle_raw_input(self, input_data, META, content_length, boundary, encoding=None):
        self.activated = True


def too_large():
    return wrapped.WrappedError("photo_too_large", "That photo is too large. Send one under 8 MB.", 413)


def _required():
    return wrapped.WrappedError("photo_required", "Add a photo of you to continue.")


def check_body(request):
    """Refuse an empty or oversized body before any of it is parsed."""
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        raise _required()
    if length > MAX_BODY:
        raise too_large()


@sensitive_variables()
def clean(upload):
    """A fresh JPEG of the upload: upright, at most ``CLIENT_PHOTO_SIDE`` and with no metadata."""
    if upload is None:
        raise _required()
    invalid = wrapped.WrappedError("photo_invalid", "That photo couldn't be read. Send a JPEG or PNG.")
    try:
        if (getattr(upload, "size", 0) or 0) > wrapped.MAX_PHOTO_BYTES:
            raise too_large()
        raw = upload.read(wrapped.MAX_PHOTO_BYTES + 1)
    finally:
        upload.close()
    if len(raw) > wrapped.MAX_PHOTO_BYTES:
        raise too_large()
    if not raw:
        raise _required()
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw)) as picture:
            kind = "JPEG" if picture.format == "MPO" else picture.format
            if kind not in CONTENT_TYPES or max(picture.size) > MAX_SIDE or min(picture.size) < MIN_SIDE:
                raise invalid
            picture.load()
            upright = ImageOps.exif_transpose(picture)
            if upright.mode in ("RGBA", "LA", "PA") or (upright.mode == "P" and "transparency" in upright.info):
                rgba = upright.convert("RGBA")
                clean_image = Image.new("RGB", rgba.size, "white")
                clean_image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                clean_image = upright.convert("RGB")
            clean_image.thumbnail((wrapped.CLIENT_PHOTO_SIDE, wrapped.CLIENT_PHOTO_SIDE))
            out = io.BytesIO()
            clean_image.save(out, "JPEG", quality=90)
    except wrapped.WrappedError:
        raise
    except Exception:
        raise invalid from None
    return SimpleUploadedFile("wrapped.jpg", out.getvalue(), "image/jpeg")


def _flag(value):
    """A form tick. Anything other than a clear yes is not consent."""
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


@sensitive_variables()
def submit(user, data, files, *, client_id="", platform=""):
    """Start (or retry) the member's Wrapped from one uploaded photo."""
    row = wrapped.current(user)
    if not wrapped.available(user, row):
        raise wrapped._unavailable()
    if not switched_on():
        raise wrapped.WrappedError("upload_unavailable", UNAVAILABLE, 503)
    if wrapped_capture.enabled():
        raise wrapped.WrappedError("upload_unavailable", CAMERA_INSTEAD, 409)
    if not _has_check_in(user):
        raise wrapped.WrappedError(
            "upload_unavailable", f"We couldn’t find an MLAI event check-in for you in {wrapped.year()}.", 409,
        )
    if set(data) - FIELDS or set(files) != {"photo"} or len(files.getlist("photo")) != 1:
        raise wrapped._invalid()
    if data.get("consent_version") != CONSENT_VERSION:
        raise wrapped.WrappedError("consent_version_changed", "Please read the updated notice.", 409)
    consent = _flag(data.get("consent_photo_match"))
    if consent is not True:
        raise wrapped._invalid()
    wrapped._check_startable(row)
    if row and row.state != wrapped.State.WITHDRAWN and (
            row.consent_version not in wrapped.AUTOMATIC_VERSIONS or row.maker != wrapped.MEDIA_INTEL
            or row.selfie or wrapped.maker._withdrawing(row)):
        raise wrapped.WrappedError("restart_required", "Delete your earlier request or wait for cleanup.", 409)
    photo = clean(files["photo"])
    with photo:
        return wrapped.start(
            user, photo=photo, consent_version=CONSENT_VERSION, photo_match=consent,
            client_id=client_id, platform=platform, capture=wrapped_capture._version(row), gate=sys.modules[__name__],
        )
