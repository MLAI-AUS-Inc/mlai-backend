"""What the pictures on a founder's website have in common, so that the pictures in their articles can look like them.

A worker finds that out in a job of its own (content-factory's ``docs/decisions.md``, 2027-01-02-picture-plan) and writes it into
``facts["pictures"]``: ``found`` is ``style``, ``too_few``, ``too_different`` or ``not_seen``. With a style come its ``plan`` and the
addresses of some pictures it was seen in (``shown``). ``again`` is when it is worth another look. It goes when the founder leaves.
"""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Dict, List

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from content_factory.website_models import WebsiteConnection

from . import files, queue
from .models import WebsiteJob, WebsiteSetup

logger = logging.getLogger(__name__)
_AGAIN = timedelta(days=1)


def seen(connection) -> Dict[str, Any]:
    """What we know about them, or nothing."""
    if connection is None or connection.state != WebsiteConnection.State.CONNECTED:
        return {}
    facts = WebsiteSetup.objects.filter(connection=connection).values_list("facts", flat=True).first() or {}
    found = facts.get("pictures")
    return found if isinstance(found, dict) else {}


def shown(found: Dict[str, Any]) -> List[str]:
    """Links to the pictures that the style comes from, for a screen. None when our storage doesn't answer: words are enough then."""
    try:
        return [files.to_open(str(address)) for address in found.get("shown") or ()]
    except Exception:
        logger.exception("website_own_pictures_not_shown")
        return []


@transaction.atomic
def look(connection, *, connected: bool = False) -> bool:
    """Have a worker look, when nobody has or it is time again. At most once a day, but for a website that was ``connected`` a moment
    ago. True while somebody is about to or at it."""
    if connection is None or connection.state != WebsiteConnection.State.CONNECTED:
        return False
    setup = WebsiteSetup.objects.filter(connection=connection).only("facts").first()
    if setup is None:
        return False
    unfinished = queue.unfinished(connection)
    if any(queue.PICTURES in job.about for job in unfinished):
        return True
    if any(job.kind in (WebsiteJob.CONNECT, WebsiteJob.DISCONNECT) for job in unfinished):
        return False                    # It may be another website in a moment.
    found = setup.facts.get("pictures") or {}
    if found and (parse_datetime(str(found.get("again") or "")) or timezone.now()) > timezone.now():
        return False
    lately = WebsiteJob.objects.filter(connection=connection, about__contains=[queue.PICTURES], created_at__gt=timezone.now() - _AGAIN)
    if lately.exists() and not (connected and not found):
        return False
    try:
        queue.ask(connection, WebsiteJob.CHECK, about=[queue.PICTURES], request={"pictures": True})
    except queue.Leaving:
        return False
    return True
