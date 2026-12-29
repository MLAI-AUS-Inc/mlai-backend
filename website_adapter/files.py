"""What a founder looks at of a change to their website: pictures of its pages, and those pages themselves, as they were
built with it. All of it is private, and kept beside the job. It goes when the founder leaves (``ending.tidy_up``)."""
from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
import gzip
import io
import logging
import re
from typing import Any, Dict, Iterable, List, Mapping
import zlib

from django.core.cache import cache

from .changes import NotAllowed, read_bytes

logger = logging.getLogger(__name__)

MOST_BYTES = 5 * 1024 * 1024
MOST_PAGE, MOST_OPEN = 7 * 1024 * 1024, 40 * 1024 * 1024        # Packed, and as it is shown.
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,80}")
KEPT = ("pictures", "pages")            # What a check or a connect says was kept, each with its ``address``.
_OPEN = timedelta(hours=3)


def keep(job, name: str, *, jpeg: str = "", page: str = "") -> Dict[str, str]:
    """Save one picture, or one whole page, packed. ``address`` is what to write down: ``to_open`` turns that of a picture
    into one that a screen can show, and ``page_at`` gives the page."""
    data = read_bytes(page or jpeg, most=MOST_PAGE if page else MOST_BYTES)
    if not _NAME.fullmatch(str(name)) or not (_unpacked(data).startswith("<") if page else data.startswith(b"\xff\xd8")):
        raise NotAllowed("A picture is a JPEG, and a page is packed HTML. Each has a plain name")
    if name.startswith("d-") and "directory_v1" in job.request and not name.endswith("-" + sha256(data).hexdigest()[:14]):
        raise NotAllowed("The directory asset does not match its checksum")
    address = f"{folder_of(job)}{name}.{'html.gz' if page else 'jpg'}"
    from core.firebase_utils import get_storage_bucket

    get_storage_bucket().blob(address).upload_from_string(data, content_type="application/gzip" if page else "image/jpeg")
    return {"name": name, "address": address}


def folder_of(job) -> str:
    return f"{_folder_of_all(job.connection_id)}{job.pk}/"


def _folder_of_all(connection_id) -> str:
    return f"website-adapter/{connection_id}/"


def forget(job) -> None:
    """Delete everything that was kept beside a job, for good."""
    from core.firebase_utils import delete_storage_folder

    delete_storage_folder(folder_of(job))


def forget_all(connection_id) -> None:
    """The same for every job on a website."""
    from core.firebase_utils import delete_storage_folder

    delete_storage_folder(_folder_of_all(connection_id))


def without(found: Mapping[str, Any], folder: str) -> Dict[str, Any]:
    """What a check or a connect said, less what was kept in this folder."""
    left = dict(found)
    if "directory" in found:
        left["directory"] = {**found["directory"], "previews": []}
    for name in KEPT:
        there = found.get(name) or ()
        rest = [each for each in there if not str(each.get("address")).startswith(folder)]
        if rest:
            left[name] = rest
        elif there:
            del left[name]
    return left


def _unpacked(data: bytes) -> str:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as file:
            found = file.read(MOST_OPEN + 1)
        if len(found) <= MOST_OPEN:
            return found.decode()
    except (OSError, EOFError, ValueError, zlib.error):
        pass
    raise NotAllowed("This page could not be opened")


def page_at(address: str) -> str:
    """A page that was kept, as HTML."""
    if not address.startswith("website-adapter/") or not address.endswith(".html.gz"):
        raise ValueError("This is not one of our pages")
    from core.firebase_utils import download_storage_object_bytes

    return _unpacked(download_storage_object_bytes(address))


def to_open(address: str) -> str:
    """An address that shows a kept picture for the next hours, to whoever has it. It stays the same for a while, so a
    screen that asks again and again doesn't load the picture again."""
    if not address.startswith("website-adapter/"):
        raise ValueError("This is not one of our pictures")
    from core.firebase_utils import create_signed_read_url

    return cache.get_or_set(f"website_adapter:open:{address}", lambda: create_signed_read_url(address, expires_in=2 * _OPEN), _OPEN.total_seconds())


def shown(pictures: Iterable[Mapping[str, str]]) -> List[Dict[str, str]]:
    """The pictures of a check, for a screen: ``page``, ``width`` and ``link``. None when our storage doesn't answer: words
    are enough then."""
    try:
        return [{"page": each["page"], "width": each["width"], "link": to_open(each["address"])} for each in pictures]
    except Exception:
        logger.exception("website_pictures_not_shown")
        return []
