"""Owner-only Articles diagnosis. Reading it never reassigns or wakes a run."""
import hashlib
import json
import re
from uuid import UUID

from django.conf import settings
from django.utils import timezone

from . import article_roo_alerts as alerts
from .website_connections import contract_for, observed_source_sha, scoped_run_contract
from .website_operations import deletion_epoch, workflow_operation_state

SHA = re.compile(r"[0-9a-f]{40}")
COPY = {
    "public_build": ("We couldn’t build your public pages",
                     "We saw the same build error on a copy of your site without our article changes.",
                     "Ask your developer to run the public build with the saved dependency versions, "
                     "fix the first compiler error and test the build again. Keep passwords and keys out of chat."),
    "public_start": ("The website couldn’t start",
                     "The original site couldn’t open in our private preview.",
                     "Check which public settings let the site start for a signed-out visitor."),
    "public_data": ("The public pages need content",
                    "The preview couldn’t load the public content your site expects.",
                    "Check whether an approved public copy is available. Keep private records private."),
    "hosting_rules": ("We need to confirm which pages open",
                      "We couldn’t confirm how the host routes visitors to these pages.",
                      "Ask which public routing rules apply. Leave protected pages as they are."),
    "public_route": ("A public page didn’t open",
                     "A page we expected visitors to reach didn’t open in the original site.",
                     "Ask your developer to check that the public address opens directly and on reload."),
    "platform": ("We couldn’t finish the preview",
                 "We couldn’t confirm the preview matches your site. There’s nothing for you to change yet.",
                 "MLAI needs to check the preview before you can review it."),
}
CONDITIONS = {
    ("build", "build_failed"): "public_build",
    ("startup", "startup_failed"): "public_start",
    ("browser", "missing_public_input"): "public_data",
    ("routing", "route_conflict"): "hosting_rules",
    ("routing", "missing_route"): "public_route",
}


def mapping(value):
    return value if isinstance(value, dict) else {}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def enabled(org, *, shadow=False):
    return (str(org) in settings.ARTICLES_RECOVERY_ORGANIZATIONS
            and (settings.ARTICLES_RECOVERY_SHADOW_ENABLED if shadow else settings.ARTICLES_RECOVERY_ENABLED))


def classify(facts):
    """Require positive evidence for a narrow request. Never infer blame from an error string."""
    data = mapping(facts)
    key = data.get("stage"), data.get("observed")
    if (type(data.get("version")) is int and data["version"] == 1 and data.get("subject") == "original" and data.get("inputs") == "complete"
            and data.get("repair") in ("exhausted", "out_of_scope") and all(isinstance(v, str) for v in key)
            and data.get("requires") == CONDITIONS.get(key) and key in CONDITIONS
            and data.get("role") in ("site", "home", "listing", "article", "asset")
            and re.fullmatch("[0-9a-f]{64}", str(data.get("evidence_digest")))):
        return CONDITIONS[key]
    return "platform"


def paused(op):
    from .website_setup_doctor_repairs import queued_for
    if not op or op.action != "prepare" or op.state not in ("needs_attention", "stopped") or op.next_attempt_at:
        return False
    receipt = mapping(op.receipt)
    if (any(receipt.get(k) is not None and not isinstance(receipt[k], dict) for k in ("prompt", "user_action"))
            or mapping(receipt.get("prompt")).get("action") or receipt.get("review_setup_run_id")
            or receipt.get("status") in ("needs_you", "cancelled", "cant_be_done_yet", "awaiting_review")
            or mapping(receipt.get("user_action")).get("id") not in (None, "", "retry", "open_run", "inspect_goal")
            or any(receipt.get(k) for k in ("pr_url", "setup_pr_url", "review_ready", "cancel_requested"))
            or alerts._pending({k: v for k, v in receipt.items() if k != "user_action"})
            or queued_for(op, receipt)):
        return False
    return True


def _current_run(site, op):
    from workflow_runs.models import ContentFactoryRun
    from .founder_journey import is_hidden_run, is_retrying
    from .founder_journey_alerts import is_scheduler_run
    from .run_ownership import user_stop_intent
    from .website_staff_fixing import active, record
    receipt = mapping(op.receipt)
    held = active(op)
    run_id = (mapping(record(op)).get("run_id") if held else None) or receipt.get("child_run_id") or receipt.get("setup_run_id")
    if not run_id or any(receipt.get(k) not in (None, "", run_id) for k in ("setup_run_id", "child_run_id")):
        return None
    run = ContentFactoryRun.objects.filter(organization_id=site.organization_id, run_id=run_id,
        workflow__in=("article_system_setup", "repo_scan"), status__in=("blocked", "failed")).first()
    if (not run or run.approval_state != "not_required" or run.pr_url or is_hidden_run(run)
            or is_retrying(run) or user_stop_intent(run) or is_scheduler_run(run)
            or workflow_operation_state(run) == "running" or alerts._pending(mapping(run.result))):
        return None
    from .website_connections import _current_run_scope_filter
    from .website_prepare import SETUP_PR_RESULT_KEYS
    from .models import OrganizationContentConfig
    config = OrganizationContentConfig.objects.filter(organization_id=site.organization_id, website_connection_id=site.pk,
                                                       github_repo__iexact=site.github_repo).first()
    if not config:
        return None
    pending = mapping(mapping(config.article_system).get("pending_article_system_setup"))
    selected_id = pending.get("setup_run_id") or pending.get("setupRunId")
    current = ContentFactoryRun.objects.filter(_current_run_scope_filter(site), organization_id=site.organization_id,
        workflow="article_system_setup").order_by("-created_at", "-pk").values_list("pk", flat=True).first()
    if (current != run.pk or selected_id and selected_id != run_id
            or not selected_id and pending.get("status") == "pending_generation"
            or mapping(run.run_request).get("dispatch_pending_resolution")
            or any(data.get(key) for data in (mapping(run.result), mapping(mapping(run.result).get("article_system_setup")))
                   for key in SETUP_PR_RESULT_KEYS)
            or site.repository_mutations.filter(run_id=run_id).exclude(pr_url="").exists()):
        return None
    try:
        request = scoped_run_contract(run)
    except (TypeError, ValueError):
        # Historical requests may have conflicting nested connection scopes.
        return None
    # B5 omits the empty root from its wire scope. This never infers a nested application.
    request.setdefault("app_root", "")
    if (not site.branch or not site.repository_id or not site.installation_id
            or any(request.get(k) != v or type(request.get(k)) is not type(v)
                   for k, v in contract_for(site).items())
            or type(request.get("deletion_epoch", 0)) is not int
            or request.get("deletion_epoch", 0) != deletion_epoch(site)):
        return None
    try:
        operation = UUID(str(request.get("operation_id")))
    except ValueError:
        return None
    workflow = site.operations.filter(pk=operation, generation=site.generation, action="workflow",
                                      state__in=("failed", "blocked")).first()
    attempt = request.get("operation_attempt")
    if (not workflow or type(attempt) is not int or attempt < 1
            or mapping(workflow.payload).get("attempt") != attempt or workflow.payload.get("run_id") != run.run_id
            or workflow.payload.get("workflow") != run.workflow
            or workflow.payload.get("expected_source_sha") not in (None, "", request.get("expected_source_sha"))
            or request.get("connection_target_id") not in (None, "", config.default_publish_target_id)):
        return None
    return run, request, held


def source_chain(site, old, new, head):
    """Require every intervening change to be a recorded source-only revision."""
    from .website_goal_scope import transition_chain
    if not head or type(mapping(old).get("configuration_revision")) is not int:
        return None
    rows = site.operations.filter(generation=site.generation, action="goal-source-scope", state="completed",
        payload__to_revision__gt=old["configuration_revision"],
        payload__to_revision__lte=new["configuration_revision"]).order_by("created_at", "pk")[:16]
    return transition_chain(old, new, [r.payload for r in rows], source_sha=head)


def resolve(site, *, company_id, user_id, shadow=False):
    """Resolve from the selected website and the exact saved parent/child, never a client-supplied run."""
    from .repair_facts import current_facts
    from .website_journey import current_operation
    if (not site or site.state != "connected" or not user_id or site.authorized_by_id != user_id
            or not enabled(site.organization_id, shadow=shadow)):
        return None
    op = current_operation(site)
    if not paused(op):
        return None
    owner = mapping(op.payload)
    if (owner.get("company_id") != str(company_id) or str(owner.get("requested_by_user_id")) != str(user_id)
            or type(owner.get("attempt")) is not int or owner["attempt"] < 1):
        return None
    if site.operations.filter(generation=site.generation, action__in=("workflow", "publish", "merge", "setup", "scan"),
                              state__in=("pending", "running", "queued", "unknown", "awaiting_approval")).exists():
        return None
    result = _current_run(site, op)
    if not result:
        return None
    run, request, held = result
    handoff = mapping(op.receipt).get("status") == "handoff_prepared"
    if handoff and not alerts.handoff_proof(op, run):
        return None
    # A wiring handoff is a platform review. Prior evidence about the original
    # build cannot turn it into a request for personal advice or more work.
    facts = None if handoff else current_facts(run)
    if not facts and not held and not handoff:
        return None
    sha = request.get("expected_source_sha") or ""
    if not isinstance(sha, str) or not SHA.fullmatch(sha) or not sha.strip("0"):
        return None
    category = classify(facts)
    pin = [1, str(company_id), str(user_id), str(site.organization_id), contract_for(site), site.installation_id,
           site.site_url, deletion_epoch(site), str(op.pk), owner["attempt"], str(run.pk), request["operation_id"],
           request["operation_attempt"], sha, facts, mapping(run.result).get("generation"),
           mapping(run.result).get("state_version")]
    identity = digest(pin)
    head = observed_source_sha(site)
    from . import website_goal as goals
    goal = mapping(mapping(op.receipt).get("goal"))
    if goal:
        old = goal.get("scope")
        new = goals.scope_for(site, company_id)
        if not goals.valid_goal(goal, old) or not (goals.scope_matches(old, new) or source_chain(site, old, new, head)):
            category = "platform"
    revision = digest([identity, site.configuration_version, head, site.verified_sha, op.state, held, category,
                       mapping(mapping(op.receipt).get("goal")).get("consent"), request.get("connection_target_id")])
    return {"id": identity, "revision": revision, "companyId": str(company_id), "category": category,
            "optional": held, "site": site, "op": op, "run": run, "sourceSha": sha,
            "head": head, "facts": mapping(facts), "request": request}


def selected(company, user, *, lock=False, shadow=False):
    """An independent read, including for a sender rechecking membership after a remote lookup."""
    from founder_tools import membership
    from founder_tools.services import user_may_use_organization
    from .models import OrganizationContentConfig
    from .website_models import WebsiteConnection
    if (not company or not user.is_active or not company.organization_id or not enabled(company.organization_id, shadow=shadow)
            or not membership.companies_for_user(user).filter(pk=company.pk, profile__user_id=user.pk, profile__user__is_active=True,
                                                    organization_id=company.organization_id).exists()
            or not user_may_use_organization(user, company.organization)):
        return None
    configs = OrganizationContentConfig.objects.filter(organization_id=company.organization_id)
    site_id = configs.values_list("website_connection_id", flat=True).first()
    if not site_id:
        return None
    sites = WebsiteConnection.objects.filter(pk=site_id, organization_id=company.organization_id)
    if lock:
        company.organization.__class__.objects.select_for_update().get(pk=company.organization_id)
        sites = sites.select_for_update()
        configs = configs.select_for_update()
    site = sites.first()
    if not site or not configs.filter(website_connection_id=site_id).first():
        return None
    if lock:
        site.operations.select_for_update().filter(action="prepare", generation=site.generation).order_by("-created_at").first()
    return resolve(site, company_id=company.pk, user_id=user.pk, shadow=shadow)


def incident(case):
    """Reuse an existing staff incident. Explicit founder assistance gets one separately fenced record."""
    from .founder_test_orgs import is_test_org
    target = alerts._target()
    site, run = case["site"], case["run"]
    if not target or run.created_at < target[1] or is_test_org(site.organization_id):
        return None
    saved = alerts._incident(site, run, case["op"])
    if saved or mapping(case["op"].receipt).get("status") == "handoff_prepared":
        # A fenced automatic handoff cannot be resent under the manual key.
        return saved
    if not settings.ARTICLES_RECOVERY_SUPPORT_ENABLED:
        return None
    return {"version": 1, "kind": "recovery", "organization": str(site.organization_id),
            "connection": str(site.pk), "generation": site.generation, "deletion_epoch": deletion_epoch(site),
            "owner": target[0], "run": run.pk, "proof": case["id"], "category": case["category"],
            "company": case["companyId"], "stage": case["facts"].get("stage", "preview")}


def current_incident(row):
    from founder_tools.models import VibeRaisingCompany
    company = VibeRaisingCompany.objects.filter(pk=row.payload["company"], organization_id=row.connection.organization_id).first()
    user = row.connection.authorized_by
    case = selected(company, user) if company and user else None
    return bool(case and case["site"].pk == row.connection_id and incident(case) == row.payload)


def support(case, *, request=False):
    from .website_models import WebsiteConnectionOperation
    proof = incident(case)
    if not proof:
        return "unavailable"
    key = alerts._key(proof)
    site = case["site"]
    if request and settings.ARTICLES_RECOVERY_SUPPORT_ENABLED:
        from .article_recovery_metrics import record
        WebsiteConnectionOperation.objects.get_or_create(idempotency_key=key, defaults={
            "action": alerts.ACTION, "connection": site, "generation": site.generation, "state": "roo_queued",
            "payload": proof, "receipt": {}, "next_attempt_at": timezone.now()})
        record(case, "support", outcome="requested")
    row = site.operations.filter(action=alerts.ACTION, generation=site.generation, idempotency_key=key).first()
    if not row:
        return "available" if settings.ARTICLES_RECOVERY_SUPPORT_ENABLED else "unavailable"
    if row.payload != proof:
        return "unavailable"
    case["support_reference"] = key[-12:]
    return {"acknowledged": "acknowledged", "queued": "requested"}.get(alerts.notice_state(row), "unavailable")


def requested_review(op):
    """Project only an existing, still-current support request on the shared task.

    Private advice, recipient details and diagnostics stay on the actor-bound
    endpoint. Skip diagnosis entirely when no support event exists.
    """
    company_id = mapping(op.payload).get("company_id")
    site = getattr(op, "connection", None)
    if (not company_id or not site or not enabled(site.organization_id) or not alerts._target()
            or not paused(op) or op.generation != site.generation):
        return None
    try:
        UUID(str(company_id))
    except ValueError:
        return None
    rows = site.operations.filter(action=alerts.ACTION, generation=op.generation,
                                  payload__kind="recovery", payload__company=company_id)
    row = rows.order_by("-created_at", "-pk").first()
    if not row or not alerts._current(row):
        return None
    from .website_journey import current_operation
    current = current_operation(site)
    if not current or current.pk != op.pk or current.updated_at != op.updated_at:
        return None
    return {"state": alerts.notice_state(row), "reference": row.idempotency_key[-12:]}
