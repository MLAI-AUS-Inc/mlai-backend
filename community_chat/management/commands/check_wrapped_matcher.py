"""Check the media-intel connection independently of the member rollout."""

import json
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from community_chat import media_intel_shows as matcher
from community_chat import wrapped, wrapped_capture, wrapped_storage


def _probe():
    try:
        matcher.probe_disposal()
    except matcher.ShowError as error:
        return error.code  # Never print provider text, links, IDs or credentials.
    return "disposal_acknowledged"


class Command(BaseCommand):
    help = "Check Wrapped configuration. --probe sends a blank JPEG to media-intel without starting a show."

    def add_arguments(self, parser):
        parser.add_argument(
            "--probe", action="store_true",
            help="Check bucket metadata and send a generated blank JPEG to the pinned matcher.",
        )

    def handle(self, *, probe=False, **options):
        # Neither mode changes feature flags, looks up members or runs the worker.
        connection = "dedicated" if matcher.uses_dedicated_connection() else "shared"
        configured = matcher.configured()
        pinned = matcher.approved_matcher()
        verifier = os.access(wrapped_capture.VERIFIER, os.X_OK)
        report = {
            "connection": connection if configured else "incomplete",
            "service_pins_match": pinned,
            "camera_runtime_present": verifier,
            "rollout": {
                "wrapped": wrapped.enabled(),
                "automatic": wrapped.maker.enabled(),
                "capture": settings.COMMUNITY_CHAT_WRAPPED_LIVE_CAPTURE_ENABLED,
            },
            "bucket": "unchecked" if settings.COMMUNITY_CHAT_WRAPPED_AU_BUCKET else "unset",
            "matcher": "unchecked",
        }
        ok = matcher.approved_deployment() and verifier
        if probe and pinned:
            storage_ok = wrapped_storage.approved_bucket()
            if settings.COMMUNITY_CHAT_WRAPPED_AU_BUCKET:
                report["bucket"] = "approved" if storage_ok else "unverified"
            report["matcher"] = _probe()
            ok = ok and storage_ok and report["matcher"] == "disposal_acknowledged"
        self.stdout.write(json.dumps(report, sort_keys=True))
        if not ok:
            raise CommandError("Wrapped connection checks incomplete. See the status fields above.")
