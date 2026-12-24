"""Private storage for MLAI Wrapped photos, videos and posters.

The same bucket and the same rules as mentor introductions
(``mentoring/introduction_storage.py``): objects are created once, never made
public, and only read through short signed links pinned to one generation.
Everything a request owns sits under ``wrapped/<request id>/``.
"""

from core.firebase_utils import get_storage_bucket

TIMEOUT = 45


def prefix(request_id):
    return f"wrapped/{request_id}/"


def selfie_prefix(request_id, token):
    return f"{prefix(request_id)}selfie/{token}/"


def show_prefix(request_id, token):
    return f"{prefix(request_id)}show/{token}/"


def put(key, data, content_type):
    """Create ``key`` once; an existing object is an error, never an overwrite."""
    blob = get_storage_bucket().blob(key)
    blob.cache_control = "private, no-store"
    blob.upload_from_file(data, content_type=content_type, if_generation_match=0, timeout=TIMEOUT)
    return {"key": key, "generation": str(blob.generation)}


def sign(ref, expiry, *, download_as=None):
    """A GET link to exactly the stored generation, optionally as an attachment."""
    params = {}
    if download_as:
        params["response_disposition"] = f'attachment; filename="{download_as}"'
    return get_storage_bucket().blob(ref["key"]).generate_signed_url(
        version="v4", method="GET", expiration=expiry, generation=ref["generation"], **params,
    )


def upload_grant(key, *, size_bytes, content_type, expiry):
    """A signed PUT that only accepts the declared size and type, and only once."""
    headers = {
        "x-goog-if-generation-match": "0",
        "x-goog-content-length-range": f"{size_bytes},{size_bytes}",
    }
    url = get_storage_bucket().blob(key).generate_signed_url(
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

    blob = get_storage_bucket().blob(key)
    try:
        blob.reload(timeout=TIMEOUT)
    except NotFound:
        return None
    return str(blob.generation), blob.size, blob.content_type


def head(ref, length):
    """The first ``length`` bytes of a stored generation."""
    blob = get_storage_bucket().blob(ref["key"], generation=int(ref["generation"]))
    return blob.download_as_bytes(start=0, end=length - 1, timeout=TIMEOUT)


def read(ref, max_bytes):
    """The whole stored generation, refusing anything larger than ``max_bytes``."""
    blob = get_storage_bucket().blob(ref["key"], generation=int(ref["generation"]))
    data = blob.download_as_bytes(start=0, end=max_bytes, timeout=TIMEOUT)
    if len(data) > max_bytes:
        raise ValueError("Stored object is larger than expected")
    return data


def delete_prefix(path):
    """Remove every generation under ``path``. Missing objects are fine."""
    from google.api_core.exceptions import NotFound

    bucket = get_storage_bucket()
    for blob in bucket.list_blobs(prefix=path, versions=True, timeout=30):
        try:
            bucket.blob(blob.name, generation=blob.generation).delete(timeout=30)
        except NotFound:
            pass


def has_objects(path):
    bucket = get_storage_bucket()
    return next(iter(bucket.list_blobs(prefix=path, versions=True, max_results=1, timeout=30)), None) is not None
