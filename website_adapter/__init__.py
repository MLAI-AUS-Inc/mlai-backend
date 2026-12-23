"""A founder's website as MLAI works with it: what we know about it, every change we made in it, and the work.

Content Factory does the work and asks for it (``queue.py``). This app holds the truth. Other apps use the functions in
this file and nothing else of it. The agreement behind it is content-factory's ``docs/decisions.md``, 2026-12-23.
"""
from __future__ import annotations

from typing import Any, Dict


def on_new_path(connection) -> bool:
    """Whether this app looks after a website. Older code asks this first, and leaves the website alone when it does."""
    from .models import WebsiteSetup

    return connection is not None and WebsiteSetup.objects.filter(connection=connection).exists()


def new_path_open(user) -> bool:
    """Whether a website that ``user`` connects now comes to this app."""
    from django.conf import settings

    who = settings.WEBSITE_ADAPTER_NEW_CONNECTIONS
    return who == "on" or who == "staff" and bool(getattr(user, "is_staff", False))


def state_of(connection) -> Dict[str, Any]:
    """Where a website stands: ``{"state", "words", "action"}``. Worked out from the facts each time, never stored."""
    from .state import state_of as work_out

    return work_out(connection)
