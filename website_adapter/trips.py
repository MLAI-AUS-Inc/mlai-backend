"""How a founder's last trip to GitHub ended, when it brought no website.

GitHub sends them back to a page of ours that knows it. Many come back by another way: they press Back, close the window or
open the app on their phone, and where MLAI is installed already GitHub has nothing to ask and sends nobody anywhere. So it
is remembered for a day, and the screen says what helps whichever way they came.
"""
from __future__ import annotations

from django.core.cache import cache

from integrations.services.github_callback_reasons import CONNECTED

#: They went, and we haven't heard of them since.
ON_THEIR_WAY = "on_their_way"
_A_DAY = 86_400


def begins(organization) -> None:
    cache.set(_name(organization), ON_THEIR_WAY, _A_DAY)


def ended(organization, reason: str) -> None:
    """``reason`` is one of ``github_callback_reasons``."""
    if reason == CONNECTED:
        cache.delete(_name(organization))
    else:
        cache.set(_name(organization), reason, _A_DAY)


def last(organization) -> str:
    """``ON_THEIR_WAY``, a reason, or nothing."""
    return cache.get(_name(organization)) or ""


def _name(organization) -> str:
    return f"website_adapter:trip:{organization.pk}"
