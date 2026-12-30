"""One optional control-plane scheduler; Hermes itself does not own these jobs."""

import json
import logging
from pathlib import Path
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from agent_runtime import actions, events, runtime
from agent_runtime.models import AgentActionProposal
from agent_runtime.policy import AgentPermissionDenied
from agent_runtime.scheduler_health import report_failure

logger = logging.getLogger(__name__)


def tick(*, schedule=False, fanout=False, deliver=False, webhooks=False, native=False, limit=50, health_file=None, stdout=None):
    if not getattr(settings, "AGENT_RUNTIME_ENABLED", False):
        raise CommandError("AGENT_RUNTIME_ENABLED must be explicitly enabled.")
    if deliver and not getattr(settings, "AGENT_RUNTIME_ACTIONS_ENABLED", False):
        raise CommandError("Action delivery is disabled.")
    from agent_runtime.sources import live_access
    result = {"recovered_tasks": 0, "unknown_actions": 0,
              "scheduled": 0, "event_tasks": 0, "webhooks": 0, "sent": 0, "unconfirmed": 0, "blocked": 0,
              "errors": {}}
    marker = Path(health_file) if health_file else None

    def stage(name, operation):
        result.setdefault(name, 0)
        try:
            result[name] = operation()
        except Exception as exc:
            result["errors"][name] = result["errors"].get(name, 0) + 1
            report_failure(logger, name, exc, stdout=stdout)
        finally:
            if marker:
                try:
                    marker.touch()
                except OSError as exc:
                    result["errors"]["heartbeat"] = result["errors"].get("heartbeat", 0) + 1
                    report_failure(logger, "heartbeat", exc, stdout=stdout)

    stage("recovered_tasks", lambda: runtime.recover_tasks(limit=limit))
    stage("unknown_actions", lambda: actions.recover_actions(limit=limit))
    if schedule:
        stage("scheduled", lambda: runtime.schedule_due_responsibilities(access_checker=live_access, limit=limit))
    if fanout:
        stage("event_tasks", lambda: events.dispatch_subscriptions(access_checker=live_access, limit=limit))
    if native:
        from agent_runtime.native_installations import provision_native_installations
        from agent_runtime.native_invocations import poll_native_mentions, dispatch_native_replies, expire_native_invocations
        from agent_runtime.dot_matrix_shared import dispatch as dispatch_matrix
        stage("native_provisioned", lambda: provision_native_installations(limit=limit))
        from agent_runtime import bridge_signin, grok_routine_link, native_providers, private_inbox_link
        for app_id in native_providers.PRIVATE_AGENTS:
            if (private_inbox_link.configured(app_id) or bridge_signin.switched_on(app_id)
                    or (app_id == "grok-bot" and grok_routine_link.configured())):
                stage(f"native_provisioned_{app_id}", lambda provider=app_id: provision_native_installations(
                    limit=limit, app_id=provider))
        stage("native_invocations", lambda: poll_native_mentions(limit=limit))
        stage("native_matrix", lambda: dispatch_matrix(limit=limit))
        from content_factory.article_voice_reshape_worker import dispatch as dispatch_voice_reshapes
        stage("article_voice_reshapes", lambda: dispatch_voice_reshapes())
        from startup_updates.agent_requests import dispatch as dispatch_pulse_requests
        stage("pulse_agent_requests", lambda: dispatch_pulse_requests())
        stage("native_replies", lambda: dispatch_native_replies(limit=limit))
        stage("native_expired", lambda: expire_native_invocations(limit=limit))
        from agent_runtime.native_guest import answer_guest_mentions
        stage("native_guest_replies", lambda: answer_guest_mentions(limit=limit))
        from agent_runtime.bridge_signin import check_connections
        stage("bridge_connections", lambda: check_connections(limit=limit))
    if webhooks:
        from agent_runtime.event_webhooks import dispatch_webhooks
        stage("webhooks", lambda: dispatch_webhooks(limit=limit))

    def deliver_actions():
        from agent_runtime.sources import execute_approved_action
        ids = list(AgentActionProposal.objects.filter(status="approved").order_by("created_at").values_list("pk", flat=True)[:limit])
        for action_id in ids:
            try:
                claimed = actions.claim_action(action_id, access_checker=live_access)
                outcome = actions.deliver_claimed_action(action_id, lease_token=claimed.lease_token,
                                                          executor=execute_approved_action, access_checker=live_access)
            except (AgentPermissionDenied, runtime.AgentRuntimeError):
                result["blocked"] += 1
                continue
            result["sent" if outcome.status == "sent" else "unconfirmed"] += 1

    if deliver:
        stage("action_delivery", deliver_actions)
    return result


class Command(BaseCommand):
    help = "Recover agent work and optionally schedule, fan out events, or deliver exact approved actions. Never migrates."

    def add_arguments(self, parser):
        parser.add_argument("--health-file", default="/tmp/native-agent-heartbeat")
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--schedule", action="store_true")
        parser.add_argument("--events", action="store_true")
        parser.add_argument("--deliver-actions", action="store_true")
        parser.add_argument("--webhooks", action="store_true")
        parser.add_argument("--native", action="store_true", help="Provision native Dot bots, poll mentions and deliver invocation replies.")
        parser.add_argument("--interval", type=float, default=5)
        parser.add_argument("--limit", type=int, default=50)

    def handle(self, *args, **options):
        if not 1 <= options["interval"] <= 60 or not 1 <= options["limit"] <= 100:
            raise CommandError("Interval must be 1–60 seconds and limit 1–100.")
        marker = Path(options["health_file"])
        marker.unlink(missing_ok=True)
        while True:
            close_old_connections()
            try:
                outcome = tick(schedule=options["schedule"], fanout=options["events"],
                               deliver=options["deliver_actions"], webhooks=options["webhooks"], native=options["native"], limit=options["limit"],
                               health_file=marker, stdout=self.stdout)
                self.stdout.write(json.dumps(outcome, sort_keys=True))
            except CommandError:
                raise
            except Exception as exc:
                report_failure(logger, "tick", exc, stdout=self.stdout)
            finally:
                close_old_connections()
            if options["once"]:
                return
            time.sleep(options["interval"])
