import json
import logging
from datetime import date as calendar_date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.scheduling import run_runners
from community_chat.deletion_schedule import scheduled_cleanup, scheduled_notices
from core.slack_founder_link_retention import (
    run_scheduled_slack_founder_link_request_cleanup,
)
from content_analytics.services.report_scheduler import run_daily_article_report_scheduler
from content_factory.founder_journey_alerts import run_founder_journey_alert_sweep
from content_factory.staff_hold_alerts import run_staff_hold_alert_sweep
from content_factory.founder_stuck_alerts import run_founder_stuck_alert_sweep
from content_factory.website_setup_doctor_repairs import run_setup_doctor_repair_sweep
from content_factory.system_stopped_runs import run_system_stopped_run_sweep
from content_factory.website_connection_invariants import run_connection_invariant_sweep
from content_factory.founder_journey_sweeps import scheduled_founder_journey_sweeps
from founder_articles.runs import collect as collect_founder_articles
from startup_updates.pulse_notifications import scheduled_pulse_sweeps
from content_factory.founder_website_checks import scheduled_founder_website_checks
from content_factory.self_heal_sweeps import scheduled_self_heal_sweeps
from content_factory.article_recovery_checks import sweep as schedule_article_rechecks
from content_factory.reconciliation import run_content_factory_reconciliation_sweep
from content_factory.run_reconciliation import run_authoritative_reconciliation_sweep
from content_factory.run_terminal_settlement import run_terminal_settlement_sweep
from content_factory.website_reconciliation import process_website_connection_operations
from content_factory.website_live_status import run_live_status_sweep
from content_factory.website_deploy_link import run_article_live_sweep
from content_factory.dispatch_outbox import process_dispatch_outbox
from content_factory.services.island_refresh_scheduler import run_island_refresh_scheduler
from crm.arcade_delivery import run_arcade_prize_delivery
from crm.blasts import run_blast_dispatch_scheduler
from crm.listmonk_sync import run_listmonk_sync_scheduler
from crm.luma_sync import run_luma_guest_sync_scheduler
from crm.reminders import run_reminder_scheduler
from crm.warmup import run_warmup_scheduler
from crm.deliverability.guardian import run_deliverability_guard
from crm.deliverability.day_close import run_stream_day_close
from crm.deliverability.monitors.runner import run_deliverability_monitors
from crm.deliverability.alerts import run_daily_digest
from crm.deliverability.preflight.seeds import run_seed_checks
from crm.engagement_refresh import run_engagement_refresh_scheduler
from crm.deliverability.lifecycle import run_lifecycle_refresh
from crm.deliverability.transactional import run_transactional_monitor
from crm.deliverability.import_hygiene import run_domain_hygiene
from integrations.services.daily_discovery import (
    enqueue_scheduled_discovery,
    run_daily_discovery_scheduler,
)
from integrations.services.github_installations import (
    run_github_installation_reconciliation_sweep,
)
from integrations.services.research_automations import run_research_automation_scheduler
from integrations.services.xero_reconciliation import run_daily_payout_reconciliation
from jobs.services.job_pipeline import enqueue_daily_jobs as run_daily_jobs_scheduler
from startup_grants.services import run_startup_grants_scheduler
from hospital.sim_retention import run_scheduled_sim_conversation_cleanup
from roo.cybertest_notifications import drain as drain_security_review_notifications
from roo.coding import reconcile_coding_reservations
from mentoring.instant_booking import process_due_bookings
from community_chat.intro_welcome import run_chat_intro_welcome_sweep
from community_chat.volunteer.badges.checkins import run_crm_checkin_bridge
from community_chat.volunteer.badges.daily import run_badge_daily
from community_chat.volunteer.badges.slack_public_sync import tick as run_slack_public_badges
from community_chat.volunteer.badges.delivery import run_badge_digest_delivery
from mentoring.calendar_sync import sync_due_sessions
from mentoring.feedback import run_scheduler as run_mentor_feedback_scheduler
from roo.models import ScheduledDiscoveryHeartbeat
from startup_updates.monthly_update_reminders import run_monthly_update_reminder_scheduler
from startup_updates.portfolio_reminders import dispatch_queued
from founder_tools.portfolio_snapshots import scheduled_refresh

from content_factory.website_consistency import run_website_consistency_sweep

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run the scheduled daily discovery selector or enqueue one specific replay target."

    def add_arguments(self, parser):
        parser.add_argument("--domain", help="Specific domain to enqueue.")
        parser.add_argument("--slack-user-id", help="Specific Slack user ID to enqueue.")
        parser.add_argument(
            "--local-date",
            help="Override target local date using YYYY-MM-DD.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Replay an existing terminal dispatch for the same user/domain/local date.",
        )

    def handle(self, *args, **options):
        domain = options.get("domain")
        slack_user_id = options.get("slack_user_id")
        local_date_raw = options.get("local_date")
        force = bool(options.get("force"))

        if bool(domain) != bool(slack_user_id):
            raise CommandError("--domain and --slack-user-id must be provided together.")

        local_date = None
        if local_date_raw:
            try:
                local_date = calendar_date.fromisoformat(str(local_date_raw))
            except ValueError as exc:
                raise CommandError("--local-date must use YYYY-MM-DD format.") from exc

        if domain and slack_user_id:
            result = enqueue_scheduled_discovery(
                domain=domain,
                slack_user_id=slack_user_id,
                local_date=local_date,
                force=force,
            )
            self.stdout.write(json.dumps(result, sort_keys=True))
            if result.get("status") == "failed":
                raise CommandError(result.get("error") or "Scheduled discovery enqueue failed.")
            return

        heartbeat, _ = ScheduledDiscoveryHeartbeat.objects.get_or_create(
            name="scheduled_discovery",
        )
        heartbeat.last_started_at = timezone.now()
        heartbeat.last_error = ""
        heartbeat.save(update_fields=["last_started_at", "last_error", "updated_at"])

        results, failures = run_runners((
            ("daily_discovery", run_daily_discovery_scheduler),
            ("jobs", run_daily_jobs_scheduler),
            # Roo's daily grants scan for 1-2 startups. Off unless
            # STARTUP_GRANTS_ENABLED; one short submit/poll step per tick.
            ("startup_grants", run_startup_grants_scheduler),
            # Drives the daily research-topic email/Slack/WhatsApp send (8am slot).
            # Idempotent per run, so it is safe to tick every scheduler loop.
            ("research_automations", run_research_automation_scheduler),
            # Closes runs whose content-factory callbacks were permanently
            # lost (outbox retries exhaust after ~2h) and dispatch ghosts.
            # Self-throttling per run, so it is safe to tick every loop.
            # Explicit backend event admission owns every workflow and
            # nonterminal status, even after new admission is switched off.
            ("authoritative_run_reconciliation", run_authoritative_reconciliation_sweep),
            ("authoritative_terminal_settlement", run_terminal_settlement_sweep),
            ("content_factory_reconciliation", run_content_factory_reconciliation_sweep),
            # Tells ops once per stuck founder (run stopped or blocked, no
            # draft 24 h after a startup is created, Your turn for 72 h), for
            # every org. Gated by ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED and
            # bounded by ARTICLES_FOUNDER_JOURNEY_ALERTS_MAX_PER_TICK.
            # Roo's Slack welcome for intros written in MLAI Chat (paid by
            # the Volunteer pipeline, so Roo itself never sees them). Once
            # per intro, recent intros only; COMMUNITY_CHAT_INTRO_WELCOME_ENABLED.
            ("chat_intro_welcomes", run_chat_intro_welcome_sweep),
            ("founder_journey_alerts", run_founder_journey_alert_sweep),
            # Workstream 5: an article held for staff, and still held at 24 h.
            # Off unless ARTICLES_STAFF_HOLD_ALERTS_ENABLED is true.
            ("staff_hold_alerts", run_staff_hold_alert_sweep),
            # One "founder stuck" alert for every cohort: a stopped website
            # setup, a website step retrying too long, or a latest run stopped
            # with no next action. On unless ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED
            # is false; at most one bounded pass every 10 minutes.
            ("founder_stuck_alerts", run_founder_stuck_alert_sweep),
            # Setup doctor repairs: re-open a setup that stopped on a failure of
            # ours, once per stop, at most three a pass and one pass every 10
            # minutes. Off unless ARTICLES_SETUP_DOCTOR_REPAIRS_ENABLED is true.
            ("setup_doctor_repairs", run_setup_doctor_repair_sweep),
            # B22: one staff alert per website connection in a state that
            # should never happen (Ready with a scan blocker, an old open
            # operation on a Ready site, ...). Local reads only, once an hour;
            # honours ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED.
            ("connection_invariants", run_connection_invariant_sweep),
            # B24: an article run a connection or operation transition stopped
            # is restarted once (connected, consent unchanged) or keeps its
            # draft card with one Restart notice. A founder's cancel gives nothing.
            ("system_stopped_runs", run_system_stopped_run_sweep),
            ("security_review_notifications", drain_security_review_notifications),
            # Keeps each finished draft, so that the notice below finds it, and
            # settles changes that founders asked for before they left.
            ("founder_articles", collect_founder_articles),
            # P1 founder-journey sweeps (first profile, draft-ready outbox).
            # Runs only while MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED is on;
            # each sweep checks its own flag and never raises.
            ("founder_journey_sweeps", scheduled_founder_journey_sweeps),
            # Pulse: release the next month a founder queued once the one
            # before it ends (a backstop for the immediate release), and tell
            # the founder by Chat DM and email when a draft is ready or needs
            # them. Notices are off unless PULSE_RUN_NOTIFICATIONS_ENABLED.
            ("pulse_sweeps", scheduled_pulse_sweeps),
            # Independent runners keep notification failures from delaying
            # revocation. Both are off until their existing flags are enabled.
            ("chat_deletion_cleanup", scheduled_cleanup),
            ("chat_deletion_notices", scheduled_notices),
            ("founder_website_checks", scheduled_founder_website_checks),
            # Prunes stale GitHub App installations (founder uninstalled the
            # App) from the founder registry so dead rows stop poisoning the
            # "registry exists" guards. Self-throttling (min-age + probe
            # interval + batch cap), so it is safe to tick every loop.
            ("github_installation_reconciliation", run_github_installation_reconciliation_sweep),
            ("website_connection_operations", process_website_connection_operations),
            # Whether each Ready website's host shows its merged articles setup:
            # a background status with a staff alert after 24 h, never a lock.
            # Off only with ARTICLES_READY_ON_MERGE_ENABLED=false; one bounded
            # pass every 5 minutes.
            ("website_live_status", run_live_status_sweep),
            # Plan C14: merged articles not yet on the live site are re-checked
            # and alert staff once past the bound; never a gate on a draft.
            # Off unless ARTICLES_LIVE_URL_VERIFICATION_ENABLED; one bounded
            # pass every 10 minutes.
            ("article_live_checks", run_article_live_sweep),
            ("website_consistency", run_website_consistency_sweep),
            ("article_dispatch_outbox", process_dispatch_outbox),
            # P2 self-heal sweeps (policy, refunds, merge worker, notifications,
            # alert rules). Not gated by the founder-journey switch: each sweep
            # checks its own flag, and a missing or failing one never stops the next.
            ("self_heal_sweeps", scheduled_self_heal_sweeps),
            ("article_rechecks", schedule_article_rechecks),
            # Paid booking recovery continues even when new instant admission is off.
            ("mentor_booking_operations", lambda: {"status": "completed", **process_due_bookings()}),
            ("mentor_calendar_sync", lambda: {"status": "completed", **sync_due_sessions()}),
            # Asks the founder how a session went a few minutes after its booked
            # end (email + Roo Slack DM, three faces). Off unless
            # MENTOR_FEEDBACK_ENABLED and MENTOR_FEEDBACK_NOT_BEFORE are set;
            # one row per session makes every later tick a cheap check.
            ("mentor_session_feedback", run_mentor_feedback_scheduler),
            # Refreshes the durable Stripe payout ledger once per local day.
            # This never posts to Xero; posting always requires admin approval.
            ("stripe_payout_reconciliation", run_daily_payout_reconciliation),
            # Enforces the configured raw-dialogue retention window once per
            # local day. Its cache marker makes the minute scheduler tick cheap.
            ("health_hack_conversation_retention", run_scheduled_sim_conversation_cleanup),
            # Bounds terminal Roo-Founder link-request storage. The runner is
            # cache-locked and executes once per Melbourne-local day.
            (
                "slack_founder_link_request_retention",
                run_scheduled_slack_founder_link_request_cleanup,
            ),
            # Generates each analytics-enabled org's immutable daily article
            # performance brief once per org-local date after the configured
            # local hour. Gated by CONTENT_ANALYTICS_REPORTS_ENABLED; the
            # report's unique constraint makes every later tick a cheap
            # existence check.
            ("article_performance_reports", run_daily_article_report_scheduler),
            # Queues each seedable org's content-factory island refresh once per
            # org-local date after the configured local hour. Gated by
            # CONTENT_ISLANDS_SCHEDULER_ENABLED; the dispatch row's unique
            # constraint makes every later tick a cheap existence check.
            ("content_island_refresh", run_island_refresh_scheduler),
            # Sends exact-day seven-day and one-day monthly-update reminders.
            # Feature-gated, scheduled in Melbourne time, and idempotent per
            # recipient/reminder/date so the minute loop cannot double-send.
            ("monthly_update_reminders", run_monthly_update_reminder_scheduler),
            ("portfolio_pulse_reminders", dispatch_queued),
            ("startup_portfolio_snapshots", scheduled_refresh),
            # Copies MLAI Luma guests into crm contacts. Feature-gated,
            # cache-throttled to one pass per CRM_LUMA_SYNC_INTERVAL_SECONDS,
            # and paced under the calendar key's shared rate limit. A pass
            # starts no new event after crm.luma_sync.PASS_SECONDS and leaves
            # the rest to the next tick, so it cannot stall this one.
            ("crm_luma_guest_sync", run_luma_guest_sync_scheduler),
            # Sends queued crm blasts: email through listmonk, SMS and WhatsApp
            # through Twilio. Off unless a blast channel is enabled, and
            # cache-throttled to CRM_BLAST_DISPATCH_INTERVAL_SECONDS.
            ("crm_warmup", run_warmup_scheduler),
            ("crm_deliverability_monitors", run_deliverability_monitors),
            ("transactional_mail_health", run_transactional_monitor),
            ("crm_deliverability_guard", run_deliverability_guard),
            ("crm_deliverability_digest", run_daily_digest),
            ("crm_seed_checks", run_seed_checks),
            ("crm_stream_day_close", run_stream_day_close),
            # Automatic event reminders (day before, hour before). Off unless
            # CRM_AUTO_REMINDERS_ENABLED; queues through the normal blast path.
            ("crm_event_reminders", run_reminder_scheduler),
            ("arcade_prize_delivery", run_arcade_prize_delivery),
            ("crm_blast_dispatch", run_blast_dispatch_scheduler),
            # Polls listmonk for campaign progress, opens, clicks, bounces and
            # unsubscribes. Runs whenever listmonk is configured, throttled to
            # CRM_LISTMONK_SYNC_INTERVAL_SECONDS (about five minutes).
            ("crm_listmonk_sync", run_listmonk_sync_scheduler),
            # Activity-only daily ratings. No consent or messaging side effects.
            ("crm_engagement_refresh", run_engagement_refresh_scheduler),
            ("crm_lifecycle", run_lifecycle_refresh),
            ("crm_domain_hygiene", run_domain_hygiene),
            # Releases expired, undispatched MLAI Coding reservations and
            # resolves calls whose provider usage could not be confirmed.
            # Authenticated request paths only reconcile their own account;
            # this production scheduler is the sole global sweep.
            ("coding_reconciliation", lambda: {"status": "completed", **reconcile_coding_reservations()}),
            # Bridges CRM check-ins (stored by crm_luma_guest_sync above) on or
            # after ..._ATTENDANCE_AUTO_SYNC_FROM to verified accounts' attendance.
            # Off unless ..._ATTENDANCE_AUTO_SYNC_ENABLED; throttled like the Luma
            # sync. Kept last so a fault here can never skip another runner.
            ("volunteer_attendance_from_crm", run_crm_checkin_bridge),
            # Runs the badge rules once a Melbourne day from 07:00 and builds
            # the day's badge report. Off unless COMMUNITY_CHAT_BADGES_DAILY_ENABLED;
            # writes grants only with ..._AUTO_GRANT_ENABLED and a rule's own
            # live_from (shadow otherwise). Never raises; kept last.
            ("volunteer_badges_slack_rooms", run_slack_public_badges),
            ("volunteer_badges_daily", run_badge_daily),
            # Sends the day's badge report as one Public Roo DM per recipient
            # (rows queued by the daily job above). Off unless
            # COMMUNITY_CHAT_BADGES_DAILY_ENABLED; at most 20 a tick within a
            # 20 s budget, never retries an ambiguous send. Never raises; kept last.
            ("volunteer_badges_digest_delivery", run_badge_digest_delivery),
        ))
        self.stdout.write(json.dumps(results, sort_keys=True))
        if failures:
            error = f"Scheduled runner(s) failed: {', '.join(failures)}"
            ScheduledDiscoveryHeartbeat.objects.filter(
                name="scheduled_discovery"
            ).update(
                last_failed_at=timezone.now(),
                last_error=error,
                updated_at=timezone.now(),
            )
            raise CommandError(error)
        ScheduledDiscoveryHeartbeat.objects.filter(
            name="scheduled_discovery"
        ).update(
            last_succeeded_at=timezone.now(),
            last_error="",
            updated_at=timezone.now(),
        )
