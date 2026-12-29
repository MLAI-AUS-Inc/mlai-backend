"""Private storage for MLAI Wrapped photos, videos and posters.

Live captures use a separate Australian bucket. Keys and cleanup jobs pin the
bucket name so a config change can't make a purge succeed against an empty
replacement. Historical requests retain the original Firebase bucket.
"""

import re

from django.conf import settings

from core.firebase_utils import get_storage_bucket

TIMEOUT = 45
AU_ROOT = "wrapped/au/"


def _private_bucket(name):
    if (not name or name != settings.COMMUNITY_CHAT_WRAPPED_AU_BUCKET
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", name)):
        raise OSError("Wrapped bucket configuration missing or changed")
    default = get_storage_bucket()
    if default.name == name:
        raise OSError("Wrapped requires a dedicated bucket")
    return default.client.bucket(name)


def _bucket(path):
    if path.startswith(AU_ROOT):
        return _private_bucket(path[len(AU_ROOT):].split("/", 1)[0])
    return get_storage_bucket()


def live_prefix(request_id):
    """Each cleanup job identifies the exact bucket used at delivery."""
    return f"{AU_ROOT}{settings.COMMUNITY_CHAT_WRAPPED_AU_BUCKET}/{request_id}/"


def request_prefix(row):
    """Find the original destination even if live capture has been disabled."""
    key = (row.video or {}).get("key", "")
    if key.startswith(AU_ROOT):
        name = key[len(AU_ROOT):].split("/", 1)[0]
        return f"{AU_ROOT}{name}/{row.pk}/"
    return prefix(row.pk)


def approved_bucket():
    """Check the actual destination, including recoverable copies after a delete."""
    expected = settings.COMMUNITY_CHAT_WRAPPED_AU_BUCKET
    if not expected:
        return False
    try:
        bucket = _private_bucket(expected)
        if bucket.name != expected:
            return False
        bucket.reload(timeout=5)
        iam = bucket.iam_configuration
        return (iam.public_access_prevention == "enforced"
                and iam.uniform_bucket_level_access_enabled is True
                and not bucket.default_event_based_hold
                and bucket.location in {"AUSTRALIA-SOUTHEAST1", "AUSTRALIA-SOUTHEAST2"}
                and not bucket.versioning_enabled and not bucket.retention_period
                and not bucket.soft_delete_policy.retention_duration_seconds)
    except Exception:
        # Includes missing metadata permissions. Never downgrade to unverified storage.
        return False


def prefix(request_id):
    return f"wrapped/{request_id}/"


def selfie_prefix(request_id, token):
    return f"{prefix(request_id)}selfie/{token}/"


def show_prefix(request_id, token):
    return f"{prefix(request_id)}show/{token}/"


def put(key, data, content_type):
    """Create ``key`` once; an existing object is an error, never an overwrite."""
    blob = _bucket(key).blob(key)
    blob.cache_control = "private, no-store"
    blob.upload_from_file(data, content_type=content_type, if_generation_match=0, timeout=TIMEOUT)
    return {"key": key, "generation": str(blob.generation)}


def sign(ref, expiry, *, download_as=None):
    """A GET link to exactly the stored generation, optionally as an attachment."""
    params = {}
    if download_as:
        params["response_disposition"] = f'attachment; filename="{download_as}"'
    return _bucket(ref["key"]).blob(ref["key"]).generate_signed_url(
        version="v4", method="GET", expiration=expiry, generation=ref["generation"], **params,
    )


def upload_grant(key, *, size_bytes, content_type, expiry):
    """A signed PUT that only accepts the declared size and type, and only once."""
    headers = {
        "x-goog-if-generation-match": "0",
        "x-goog-content-length-range": f"{size_bytes},{size_bytes}",
    }
    url = _bucket(key).blob(key).generate_signed_url(
        version="v4", expiration=expiry, method="PUT", content_type=content_type, headers=headers.copy(),
    )
    return {
        "upload_method": "PUT", "upload_url": url,
        "upload_headers": {"Content-Type": content_type, **headers},
        "expires_at": expiry,
    }


def info(key):
    """(generation, size, content type) of the live object, or None when absent."""
    from google.api_core.exceptions import NotFound

    blob = _bucket(key).blob(key)
    try:
        blob.reload(timeout=TIMEOUT)
    except NotFound:
        return None
    return str(blob.generation), blob.size, blob.content_type


def head(ref, length):
    """The first ``length`` bytes of a stored generation."""
    blob = _bucket(ref["key"]).blob(ref["key"], generation=int(ref["generation"]))
    return blob.download_as_bytes(start=0, end=length - 1, timeout=TIMEOUT)


def read(ref, max_bytes):
    """The whole stored generation, refusing anything larger than ``max_bytes``."""
    blob = _bucket(ref["key"]).blob(ref["key"], generation=int(ref["generation"]))
    data = blob.download_as_bytes(start=0, end=max_bytes, timeout=TIMEOUT)
    if len(data) > max_bytes:
        raise ValueError("Stored object is larger than expected")
    return data


def delete_prefix(path):
    """Remove every generation under ``path``. Missing objects are fine."""
    from google.api_core.exceptions import NotFound

    bucket = _bucket(path)
    for blob in bucket.list_blobs(prefix=path, versions=True, timeout=30):
        try:
            bucket.blob(blob.name, generation=blob.generation).delete(timeout=30)
        except NotFound:
            pass


def has_objects(path):
    bucket = _bucket(path)
    return next(iter(bucket.list_blobs(prefix=path, versions=True, max_results=1, timeout=30)), None) is not None
