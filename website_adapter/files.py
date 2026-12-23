"""Pictures a founder looks at: their pages before and after a change. They are private, and kept beside the job."""
from __future__ import annotations

from datetime import timedelta
import re
from typing import Dict

from .changes import NotAllowed, read_bytes

MOST_BYTES = 5 * 1024 * 1024
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,80}")


def keep(job, name: str, jpeg: str) -> Dict[str, str]:
    """Save one picture. ``address`` is what to write down: ``to_open`` turns it into one that a screen can show."""
    data = read_bytes(jpeg, most=MOST_BYTES)
    if not _NAME.fullmatch(str(name)) or not data.startswith(b"\xff\xd8"):
        raise NotAllowed("A picture is a JPEG with a plain name")
    address = f"website-adapter/{job.connection_id}/{job.pk}/{name}.jpg"
    from core.firebase_utils import get_storage_bucket

    get_storage_bucket().blob(address).upload_from_string(data, content_type="image/jpeg")
    return {"name": name, "address": address}


def to_open(address: str, *, hours: int = 6) -> str:
    """An address that shows a kept picture for a few hours, to whoever has it."""
    if not address.startswith("website-adapter/"):
        raise ValueError("This is not one of our pictures")
    from core.firebase_utils import create_signed_read_url

    return create_signed_read_url(address, expires_in=timedelta(hours=hours))
