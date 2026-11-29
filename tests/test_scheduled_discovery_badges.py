"""Scheduler smoke test: one tick with every badge flag off (02 §7.1)."""

from io import StringIO
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

BADGE_RUNNERS = (
    "volunteer_attendance_from_crm", "volunteer_badges_slack_rooms",
    "volunteer_badges_daily", "volunteer_badges_digest_delivery",
)


@override_settings(
    COMMUNITY_CHAT_BADGE_SLACK_ENABLED=False,
    COMMUNITY_CHAT_BADGES_DAILY_ENABLED=False,
    COMMUNITY_CHAT_BADGES_AUTO_GRANT_ENABLED=False,
    COMMUNITY_CHAT_BADGES_APPROVAL_GRANTS_ENABLED=False,
    COMMUNITY_CHAT_VOLUNTEER_ATTENDANCE_AUTO_SYNC_ENABLED=False,
)
class BadgeRunnersSmokeTests(SimpleTestCase):
    def test_badge_runners_are_last_and_disabled_with_every_flag_off(self):
        from core.management.commands import run_scheduled_discovery as scheduler
        from core.scheduling import run_runners, runner_failed

        seen = {}

        def run_badges_only(runners):
            names = [name for name, _ in runners]
            self.assertEqual(tuple(names[-len(BADGE_RUNNERS):]), BADGE_RUNNERS)
            results, failures = run_runners([pair for pair in runners if pair[0] in BADGE_RUNNERS])
            seen.update(results)
            self.assertEqual(failures, [])
            return results, failures

        with (
            patch.object(scheduler, "run_runners", side_effect=run_badges_only),
            patch.object(scheduler.ScheduledDiscoveryHeartbeat, "objects") as heartbeats,
        ):
            heartbeats.get_or_create.return_value = (Mock(), False)
            scheduler.Command(stdout=StringIO()).handle()
        self.assertEqual(set(seen), set(BADGE_RUNNERS))
        for name, result in seen.items():
            self.assertEqual(result["status"], "disabled", name)
            self.assertFalse(runner_failed(result), name)
