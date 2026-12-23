"""Pictures a founder looks at: their pages before and after a change. They are private, and kept beside the job."""
from __future__ import annotations

from datetime import timedelta
import logging
import re
from typing import Dict, Iterable, List, Mapping

from django.core.cache import cache

from .changes import NotAllowed, read_bytes

logger = logging.getLogger(__name__)

MOST_BYTES = 5 * 1024 * 1024
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,80}")
_OPEN = timedelta(hours=3)


def keep(job, name: str, jpeg: str) -> Dict[str, str]:
    """Save one picture. ``address`` is what to write down: ``to_open`` turns it into one that a screen can show."""
    data = read_bytes(jpeg, most=MOST_BYTES)
    if not _NAME.fullmatch(str(name)) or not data.startswith(b"\xff\xd8"):
        raise NotAllowed("A picture is a JPEG with a plain name")
    address = f"website-adapter/{job.connection_id}/{job.pk}/{name}.jpg"
    from core.firebase_utils import get_storage_bucket

    get_storage_bucket().blob(address).upload_from_string(data, content_type="image/jpeg")
    return {"name": name, "address": address}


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
