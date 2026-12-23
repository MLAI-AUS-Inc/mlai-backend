"""Private, append-only observations for an opted-in pilot. No delivery credit for a handback."""
from collections import Counter
import logging

from django.db import transaction
from django.utils import timezone

from agent_runtime.models import AgentEvent
from .article_recovery import COPY, digest, enabled, mapping

logger = logging.getLogger(__name__)
SOURCE = "articles-recovery-history"
TYPE = "articles.recovery.v1"
OUTCOMES = {
    "eligible": ("assisted", "optional", "platform"),
    "advice": ("preparing", "queued", "sent", "replied", "unknown", "rejected", "expired"),
    "check": ("queued", "verified", "failed", "unknown", "stale", "unchanged", "unrelated", "unavailable"),
    "support": ("requested", "acknowledged"),
    "continuation": ("reserved",),
}
STAGES = {"build", "startup", "routing", "browser", "preview", "discovery"}


def _resource(site_id):
    return "_articles-metrics:" + digest(str(site_id))


def purge(site_id):
    """No general event subscription or external recipient owns this resource."""
    return AgentEvent.objects.filter(resource=_resource(site_id), source=SOURCE, event_type=TYPE).delete()[0]


def record(case, event, *, outcome=None, nonce=""):
    """Deduplicate by occurrence. Never record member, recipient, site content or untrusted strings."""
    if event not in OUTCOMES or outcome not in OUTCOMES[event] or case.get("category") not in COPY:
        return
    try:
        from .website_models import WebsiteConnection
        site = case["site"]
        if not enabled(site.organization_id):
            return
        with transaction.atomic():
            # Serialize against erasure. All callers already holding locks take the site first.
            if not WebsiteConnection.objects.select_for_update().filter(pk=site.pk, state="connected",
                    generation=site.generation, organization_id=site.organization_id).exists():
                return
            stage = mapping(case.get("facts")).get("stage")
            parent = case.get("op")
            now = timezone.now()
            age = max(0, int((now - getattr(parent, "created_at", now)).total_seconds()))
            payload = {"version": 1, "case": digest(case["id"]), "category": case["category"],
                       "goal": digest(str(getattr(parent, "pk", case["id"]))),
                       "stage": stage if stage in STAGES else "unknown", "workflow": "article_system_setup",
                       "mode": "steps" if event == "advice" else "none", "event": event,
                       "outcome": outcome, "elapsed_seconds": age,
                       "points": None if event == "continuation" else 0, "all_in_cost": None}
            AgentEvent.objects.get_or_create(source=SOURCE, source_event_id=digest([case["id"], event, outcome, str(nonce)]),
                defaults={"resource": _resource(site.pk), "event_type": TYPE, "payload": payload, "actor_kind": "system",
                          "occurred_at": now, "payload_hash": digest(payload)})
    except Exception:
        # Loss of a metric must never mask the durable result of a message, refund or lease.
        logger.warning("article_recovery_metric_unavailable")


def observe_stop(operation_id):
    """An observed eligible stop counts even if the owner never clicks. GETs remain side-effect free."""
    from . import article_recovery as recovery
    from .website_models import WebsiteConnectionOperation
    try:
        op = WebsiteConnectionOperation.objects.select_related("connection").filter(pk=operation_id, action="prepare").first()
        if not op:
            return
        case = recovery.resolve(op.connection, company_id=op.payload.get("company_id"), user_id=op.connection.authorized_by_id)
        if case and case["op"].pk == op.pk:
            outcome = "platform" if case["category"] == "platform" else "optional" if case["optional"] else "assisted"
            record(case, "eligible", outcome=outcome)
    except Exception:
        logger.warning("article_recovery_stop_observation_unavailable")


def summarize(rows):
    """Count unique attempts and goals, without projecting delivery from a send, a reply or a passing original."""
    totals = Counter()
    eligible, verified, continued, help_requested = set(), set(), set(), set()
    for data in rows:
        event, outcome = data.get("event"), data.get("outcome")
        if event not in OUTCOMES or outcome not in OUTCOMES[event]:
            continue
        totals[f"{event}.{outcome}"] += 1
        goal = data["goal"]
        if event == "eligible" and outcome != "platform":
            eligible.add(goal)
        if event == "check" and outcome == "verified":
            verified.add(goal)
        if event == "continuation":
            continued.add(goal)
        if event == "support":
            help_requested.add(goal)
    return {"events": dict(totals), "eligible_goals": len(eligible),
            "original_verified": len(verified & eligible), "continuations_reserved": len(continued & eligible),
            "help_requested": len(help_requested & eligible), "rendered_review": None, "all_in_cost": None,
            "implementation_assignments": 0}

def current_exact_reviews():
    """Count current review offers separately from opens, approvals, generated articles and clicks."""
    from django.db.models import F
    from workflow_runs.models import ContentFactoryRun
    from . import website_goal, website_setup_preview
    from .website_connections import _current_run_scope_filter
    from .website_journey import current_operation
    from .website_models import WebsiteConnectionOperation

    reviewable = set()
    checks = WebsiteConnectionOperation.objects.filter(action="article-recheck", state="ac_consumed",
        generation=F("connection__generation"), connection__state="connected").select_related("connection__organization")
    for check in checks.iterator(chunk_size=200):
        site, binding = check.connection, mapping(check.payload)
        successor = current_operation(site)
        if (not successor or str(successor.pk) != binding.get("successor")
                or successor.state != "needs_user" or successor.payload.get("recovery_check") != str(check.pk)):
            continue
        receipt = mapping(successor.receipt)
        goal = mapping(receipt.get("goal"))
        if (not website_goal.valid_goal(goal, website_goal.scope_for(site, binding.get("company")))
                or goal.get("predecessor_goal_id") != binding.get("prepare")
                or goal.get("current_source_sha") != binding.get("sha")):
            continue
        run = ContentFactoryRun.objects.filter(_current_run_scope_filter(site),
            organization_id=site.organization_id, workflow="article_system_setup").order_by("-created_at", "-pk").first()
        if (not run or run.run_id != receipt.get("setup_run_id") or run.created_at < successor.created_at
                or run.status != "awaiting_approval" or run.approval_state != "approval_required"):
            continue
        preview = mapping(website_setup_preview.founder_preview(run, site.organization))
        if (preview.get("kind") == "exact" and preview.get("approval_eligible") is True
                and preview.get("source_sha") == binding.get("sha") and preview.get("integration_verified") is True):
            reviewable.add(binding["prepare"])
    return len(reviewable)
