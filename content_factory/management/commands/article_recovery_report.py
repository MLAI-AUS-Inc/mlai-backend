"""Aggregate pilot results without exposing case or user identifiers."""
import json

from django.core.management.base import BaseCommand
from agent_runtime.models import AgentEvent
from content_factory.article_recovery_metrics import SOURCE, TYPE, current_exact_reviews, summarize


class Command(BaseCommand):
    help = "Count observed Articles recovery stops and actions. Unmeasured outcomes remain null."

    def handle(self, *args, **options):
        rows = AgentEvent.objects.filter(source=SOURCE, event_type=TYPE).values_list("payload", flat=True)
        report = summarize(rows.iterator(chunk_size=500))
        report["current_exact_setup_offers"] = current_exact_reviews()
        self.stdout.write(json.dumps(report, sort_keys=True))
