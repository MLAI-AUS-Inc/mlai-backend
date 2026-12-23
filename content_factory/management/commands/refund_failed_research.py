"""Give founders back the points for topic research that failed before the server did so by itself.

Dry-run by default: lists what would come back. Pass ``--apply`` to give it back. A payment comes back only once.
Never run ``--apply`` against production without the owner's go-ahead for that run.
"""
from django.core.management.base import BaseCommand

from content_factory.billing_lineage import TOPIC_CHARGE_PREFIX
from content_factory.island_research import refund_failed_topic_research, topic_research_by_founder
from roo.models import Ledger
from workflow_runs.models import ContentFactoryRun


class Command(BaseCommand):
    help = "Give back the points for topic research that failed and was never paid back. Dry-run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Give the points back. Without it nothing is written.")

    def handle(self, *args, **options):
        searches = points = 0
        runs = ContentFactoryRun.objects.filter(workflow="auto_discovery", status__in=("failed", "blocked", "denied"))
        for run in runs.order_by("created_at", "pk").iterator():
            key = (run.run_request or {}).get("client_request_id")
            charge = Ledger.objects.filter(idempotency_key=f"{TOPIC_CHARGE_PREFIX}{key}", kind="SPEND").first()
            if charge is None or not topic_research_by_founder(run) or Ledger.objects.filter(
                    idempotency_key=f"content_factory:topic_generation:refund:{key}").exists():
                continue
            back = refund_failed_topic_research(run) if options["apply"] else -charge.delta
            searches, points = searches + bool(back), points + back
            self.stdout.write(f"{run.created_at:%Y-%m-%d} organization {run.organization_id} run {run.run_id}: "
                              + (f"{back} points" if back else "not given back, needs a look"))
        self.stdout.write(f"Failed searches: {searches}. " + (
            f"Points given back: {points}." if options["apply"] else f"Points to give back: {points}. Nothing was written."))
