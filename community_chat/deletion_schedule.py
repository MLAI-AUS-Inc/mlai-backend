"""Drive existing bounded executors without weakening completion checks."""
from io import StringIO

from django.conf import settings
from django.core.management import call_command


def _pass(command):
    # Management command output must not corrupt the scheduler's JSON stream.
    # Leave stderr attached for overdue escalations. No case data in heartbeat.
    call_command(command, limit=5, stdout=StringIO())
    return {"status": "completed"}


def scheduled_cleanup():
    """Process access, profile and optionally inbox tasks on confirmed requests."""
    if not settings.COMMUNITY_CHAT_ACCOUNT_DELETION_WORKER_ENABLED:
        return {"status": "disabled"}
    return _pass("run_account_deletion_worker")


def scheduled_notices():
    """Process only the existing sealed completion outbox."""
    if not settings.COMMUNITY_CHAT_ACCOUNT_DELETION_NOTICE_ENABLED:
        return {"status": "disabled"}
    return _pass("send_account_deletion_notices")
