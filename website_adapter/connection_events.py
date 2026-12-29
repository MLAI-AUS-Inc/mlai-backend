"""Operational counts for the GitHub journey. Never log client or provider payloads."""
from functools import partial
import logging

from django.db import connection, transaction
from django.utils.crypto import salted_hmac

from integrations.services.github_callback_reasons import REASONS

log = logging.getLogger("website_adapter.github")
_EVENTS = {"start", "return", "inventory", "select", "correct", "refresh_access", "recheck",
           "stop_waiting", "confirm_destination", "private_result", "release_requested", "bound"}
_OUTCOMES = {*REASONS, "new", "existing", "complete", "incomplete", "match", "unknown", "differs", "accepted"}


def _opaque(kind, value):
    return salted_hmac(f"website-event:{kind}", str(value), algorithm="sha256").hexdigest()[:24] if value else "-"


def record(event, *, organization, user=None, attempt=None, target=None, outcome="accepted", platform=None):
    """Record committed transitions only. Keep account labels, URLs, credentials and article contents out."""
    if event not in _EVENTS or outcome not in _OUTCOMES:
        return
    emit = partial(
        log.info, "website_github step=%s outcome=%s workspace=%s actor=%s attempt=%s target=%s platform=%s",
        event, outcome, _opaque("workspace", organization), _opaque("actor", (organization, user) if user else None),
        _opaque("attempt", attempt), _opaque("revision", target),
        platform if platform in ("desktop-dev", "mobile", "web") else "-")
    if connection.in_atomic_block:
        transaction.on_commit(emit, robust=True)
    else:
        emit()
