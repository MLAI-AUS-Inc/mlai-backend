"""Bounded always-on synchronization; no user login is needed to populate work."""
import logging
from django.conf import settings
from contextlib import contextmanager
from contextvars import ContextVar

from integrations.models import BridgeSyncState
from .history import public_page, seed_states
from .coverage import failure_code
from .inbox import enabled
from .private_history import private_page
from .scheduler import BudgetDeferred, LeaseLost, claim_job, fail_job, locked_job
from .request_priority import request_priority

logger = logging.getLogger(__name__)
_current_lease = ContextVar("message_sync_job_lease", default=None)


@contextmanager
def job_context(lease):
    token = _current_lease.set(lease)
    try:
        yield
    finally:
        _current_lease.reset(token)


def fence_current_page():
    """Called by existing private persistence inside its consent transaction."""
    lease = _current_lease.get()
    if lease is not None:
        locked_job(lease)


def process_history_once(*, seed=True, prefer_import=False, prefer_live=False):
    """Run one bounded verification or history operation under a room lease."""
    if not enabled():
        return 0
    if seed:
        seed_states()
    lease = claim_job(kinds=["authority"]) if prefer_live else None
    if lease is None:
        lease = claim_job(kinds=["head", "archive", "thread"], prefer_import=prefer_import)
    if lease is None:
        return 0
    try:
        if lease.kind == "authority":
            from .member_history import refresh_community_source
            state = BridgeSyncState.objects.select_related("public_channel").get(pk=lease.state_id)
            with job_context(lease), request_priority("foreground"):
                refresh_community_source(lease, state)
            return 1
        from integrations.services.slack_chat_refresh import prioritize_open_conversations
        states = prioritize_open_conversations(
            BridgeSyncState.objects.all(), conversation_field="private_conversation_id",
        )
        state = states.select_related(
            "public_channel", "private_conversation__grant__connection",
        ).get(pk=lease.state_id)
        from .presentation import awaiting_presentation
        from . import recent_history
        recent_demand = False
        if (recent_history.enabled() and lease.kind == "archive"
                and getattr(settings, "MESSAGE_SYNC_OPEN_PRIORITY_ENABLED", True)):
            progress = lease.checkpoint
            if state.private_conversation_id:
                marker = recent_history.private_progress(state.private_conversation)
                progress = marker.metadata or {} if marker else {}
            recent_demand = recent_history.has_demand(progress)
        foreground = recent_demand or state.foreground_refresh and (lease.kind == "head" or (
            lease.kind == "archive" and getattr(settings, "MESSAGE_SYNC_OPEN_PRIORITY_ENABLED", True)
            and awaiting_presentation(state)))
        priority = "foreground" if foreground else "background"
        with job_context(lease), request_priority(priority):
            if state.private_conversation_id:
                private_page(lease, state)
            else:
                public_page(lease, state)
        return 1
    except LeaseLost:
        return 0
    except Exception as exc:
        try:
            deferred = isinstance(exc, BudgetDeferred)
            fail_job(
                lease, error_code=failure_code(exc),
                retry_after=exc.retry_after if deferred else None,
                return_turn=deferred and exc.return_history_turn,
            )
        except LeaseLost:
            pass
        if not isinstance(exc, BudgetDeferred):
            logger.warning("message_sync_page_failed job_id=%s error_code=%s", lease.job_id, failure_code(exc))
        return 0
