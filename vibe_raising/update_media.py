"""Retain owner-authored source/video fields omitted by narrower update clients."""

from copy import deepcopy


_VIDEO_FIELDS = {
    "videoUrl": "url",
    "videoStoragePath": "storage_path",
    "videoContentType": "content_type",
    "videoOriginalFilename": "original_filename",
    "videoFileSizeBytes": "file_size_bytes",
}


def preserve_omitted_update_media(memo, previous, payload):
    """Copy only same-revision media fields absent from validated input.

    Explicit blank/null values have already been normalized by the serializer
    and omitted from the freshly built memo, so they clear the matching field.
    A video URL is stored twice; clearing it must remove both representations.
    No arbitrary memo keys, file lookup or audience/disclosure settings merge.
    """
    result = deepcopy(memo)
    previous = previous if isinstance(previous, dict) else {}
    if "sourceUrl" not in payload and "source_url" in previous:
        result["source_url"] = deepcopy(previous["source_url"])
    if "videoUrl" not in payload and "video_url" in previous:
        result["video_url"] = deepcopy(previous["video_url"])
    previous_video = previous.get("video")
    if not any(field in payload for field in _VIDEO_FIELDS):
        if "video" in previous:
            result["video"] = deepcopy(previous_video)
        return result
    if all(field in payload and payload[field] in (None, "") for field in _VIDEO_FIELDS):
        result.pop("video", None)
        return result
    video = deepcopy(previous_video) if isinstance(previous_video, dict) else {}
    incoming = result.get("video") or {}
    for field, key in _VIDEO_FIELDS.items():
        if field in payload:
            if key in incoming:
                video[key] = deepcopy(incoming[key])
            else:
                video.pop(key, None)
    if video:
        result["video"] = video
    else:
        result.pop("video", None)
    return result
