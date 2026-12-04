"""Private, create-only writes and generation-bound reads for mentor intros."""
from core.firebase_utils import get_storage_bucket


def prefix(version_id):
    return f'mentor-introductions/{version_id}/'


def source_key(version_id):
    return prefix(version_id) + 'source'


def upload_grant(version, expiry):
    # Both preconditions are enforced by the GCS XML endpoint on the signed PUT.
    headers = {'x-goog-if-generation-match': '0', 'x-goog-content-length-range': f'{version.size_bytes},{version.size_bytes}'}
    url = get_storage_bucket().blob(source_key(version.id)).generate_signed_url(
        version='v4', expiration=expiry, method='PUT', content_type=version.content_type, headers=headers.copy())
    return {'version': str(version.id), 'upload_method': 'PUT', 'upload_url': url,
            'upload_headers': {'Content-Type': version.content_type, **headers}, 'expires_at': expiry.isoformat()}


def source_info(version):
    from google.api_core.exceptions import NotFound
    blob = get_storage_bucket().blob(source_key(version.id))
    try:
        blob.reload()
    except NotFound:
        return None
    return str(blob.generation), blob.size, blob.content_type


def download_source(version, filename):
    get_storage_bucket().blob(source_key(version.id), generation=int(version.source_generation)).download_to_filename(
        str(filename), if_generation_match=int(version.source_generation), timeout=45)


def put(key, data, mime):
    blob = get_storage_bucket().blob(key)
    blob.cache_control = 'private, no-store'
    blob.upload_from_file(data, content_type=mime, if_generation_match=0, timeout=45)
    return {'key': key, 'generation': str(blob.generation)}


def sign(ref, expiry):
    return get_storage_bucket().blob(ref['key']).generate_signed_url(
        version='v4', method='GET', expiration=expiry, generation=ref['generation'])


def cleanup_prefix(path, keep):
    from google.api_core.exceptions import NotFound
    bucket = get_storage_bucket()
    for blob in bucket.list_blobs(prefix=path, versions=True, timeout=30):
        if (blob.name, str(blob.generation)) in keep:
            continue
        try:
            blob.delete(if_generation_match=blob.generation, timeout=30)
        except NotFound:
            pass


def has_objects(path):
    bucket = get_storage_bucket()
    return next(iter(bucket.list_blobs(prefix=path, versions=True, max_results=1, timeout=30)), None) is not None
