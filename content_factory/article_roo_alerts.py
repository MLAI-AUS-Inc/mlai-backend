"""Private Public Roo notices for exhausted, current website and preview repairs.

Use the internal goal-alert ledger so purge, erasure and public receipt exclusion
apply. The distinct roo_* states are never eligible for the ops-channel sender.
No request or worker chooses the recipient, copy or Slack destination.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .setup_delivery_contract import digest as _digest
from .website_models import WebsiteConnectionOperation
from .website_operational_alert_delivery import ACTION

logger = logging.getLogger(__name__)
PREFIX = "articles:roo:v1:"
WAITING = ("roo_queued", "roo_checking")
MAX_ATTEMPTS = 3
SENT = "We couldn't finish the website preview. We've sent the issue to the MLAI tech team."
REASONS = {
    "recovery": "The founder requested help with a blocked Articles preview.",
    "setup": "Website setup exhausted automatic repairs.",
    "handoff": "The Articles preview stopped without a reviewable change.",
    "preview": "A staff-owned article preview check exhausted automatic repairs.",
}


def _map(value):
    return value if isinstance(value, dict) else {}


def _shadow():
    return getattr(settings, "ARTICLES_ROO_ESCALATION_SHADOW_ENABLED", False) is True


def _since():
    """Both modes respect the global horizon and any later private cutoff."""
    from .founder_journey_alerts import alerts_since

    raw = getattr(settings, "CONTENT_FACTORY_ROO_ESCALATION_SINCE", "")
    if not raw:
        return alerts_since()
    start = parse_datetime(raw)
    if not start or not timezone.is_aware(start):
        raise ValueError("Roo escalation needs an activation timestamp with time zone")
    return max(start, alerts_since())


def _target():
    """Require an explicit account and rollout time. Never page for historical failures."""
    account = getattr(settings, "CONTENT_FACTORY_ROO_ESCALATION_ACCOUNT_ID", "")
    since = getattr(settings, "CONTENT_FACTORY_ROO_ESCALATION_SINCE", "")
    try:
        if not _shadow() and since and re.fullmatch(r"[1-9][0-9]{0,17}", account):
            return int(account), _since()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _recipient(account):
    from community_chat.volunteer.badges.recipients import coverage_for

    recipient = coverage_for([account]).get(account)
    if recipient and recipient.role in {"admin", "superuser"} and recipient.slack_id:
        return recipient.slack_id
    return None


def _pending(value):
    healing = _map(value.get("self_heal_v1"))
    return (any(value.get(k) for k in ("remote_outcome_unknown", "delivery_pending", "reconciliation_required",
                                       "child_resume_pending", "retryable", "user_action"))
            or bool(healing.get("next_at") or healing.get("pending_action")))


def _capture_rejection(op, run, staff):
    """A worker explicitly rejected proof for this candidate after a real recovery attempt."""
    from . import website_setup_preview as visual
    from .website_connections import observed_source_sha
    from .website_goal import stamp
    from .website_setup_preview_views import CAPTURE_CLAIM, capture_rejection_scope
    from .website_verified_setup_publication import is_recovered

    claim = _map(_map(op.payload).get(CAPTURE_CLAIM))
    proof = _map(claim.get("result"))
    ended, until = stamp(proof.get("ended_at")), stamp(claim.get("until"))
    result = _map(run.result)
    setup = _map(result.get("article_system_setup"))
    status = setup.get("status") or result.get("setup_status") or result.get("status")
    if (staff.get("repair_stop") != "setup_capture_rejected" or staff.get("step") != "verify"
            or type(staff.get("repair_rounds")) is not int or staff["repair_rounds"] != 1
            or op.receipt.get("hold_owner") != "staff" or op.receipt.get("child_run_id") != run.run_id
            or op.receipt.get("setup_run_id") not in (None, "", run.run_id)
            or claim.get("run") != run.run_id or claim.get("attempted") is not True
            or not ended or not until or not run.created_at <= ended <= until <= timezone.now()
            or proof.get("response_class") != "proof_rejected"
            or status not in {"design_preview_ready", "code_review_ready", "preview_ready"}
            or not visual._model_led(result) or not visual.required(run) or not visual.recoverable(run)
            or is_recovered(run) or result.get(visual.APPROVED) or visual.retained(result).get("kind") == "exact"
            or any(row.get(key) for row in (result, setup)
                   for key in ("pr_number", "pr_url", "draft_pr_number", "draft_pr_url", "merge_sha"))):
        return None
    scope = capture_rejection_scope(run)
    if not scope or _digest(proof) != _digest({**scope, "response_class": "proof_rejected", "ended_at": proof["ended_at"]}):
        return None
    site, saved = visual.bound_site(run, op.connection.organization)
    if (not site or site.pk != op.connection_id or saved.get("dispatch_pending_resolution")
            or type(saved.get("operation_attempt")) is not int or saved["operation_attempt"] <= 0
            or observed_source_sha(site) not in ("", scope["source_sha"])):
        return None
    if site.operations.filter(pk=scope["operation_id"], generation=op.generation, action="workflow",
            state="running", payload__workflow=run.workflow, payload__run_id=run.run_id,
            payload__attempt=saved["operation_attempt"], payload__expected_source_sha=scope["source_sha"]).exists():
        return [str(op.pk), staff["since"], _digest(proof)]
    return None


def handoff_proof(op, run):
    """Only a saved, terminal setup with matching ladder evidence can alert.

    Merely seeing a server message or a worker error code is insufficient.
    In particular a valid review path remains the founder's decision.
    """
    from .website_content_files import HANDOFF, RECEIPT_KEY, setup_delivered_not_live

    receipt = _map(op.receipt)
    marker = _map(receipt.get(RECEIPT_KEY))
    ladder = _map(setup_delivered_not_live(run.result))
    if (op.action != "prepare" or op.state != "needs_attention" or op.next_attempt_at
            or receipt.get("status") != HANDOFF or receipt.get("current_step") != "setup"
            or marker.get("version") != 1 or marker.get("run_id") != run.run_id
            or run.run_id not in (receipt.get("child_run_id"), receipt.get("setup_run_id"))
            or any(receipt.get(k) not in (None, "", run.run_id) for k in ("child_run_id", "setup_run_id"))
            or run.workflow != "article_system_setup" or run.status not in ("failed", "blocked")
            or run.approval_state != "not_required" or run.pr_url or ladder.get("outcome") != HANDOFF
            or _pending(receipt) or receipt.get("prompt") or receipt.get("review_setup_run_id")
            or _map(run.run_request).get("dispatch_pending_resolution")
            or any(item.get(k) for item in (receipt, marker, _map(ladder.get("content_files")), _map(run.result),
                                            _map(_map(run.result).get("article_system_setup")))
                   for k in ("pr_url", "setup_pr_url", "pr_number", "draft_pr_url", "draft_pr_number",
                             "review_ready", "cancel_requested", "merge_sha"))):
        return None
    return [str(op.pk), HANDOFF, marker["run_id"]]


def _handoff_incident(op, run, source):
    from .website_connections import _current_run_scope_filter, observed_source_sha
    from .website_journey import current_operation
    from workflow_runs.models import ContentFactoryRun

    proof = handoff_proof(op, run)
    if not proof:
        return None
    site = op.connection
    current = current_operation(site)
    head = observed_source_sha(site)
    if (not current or current.pk != op.pk or handoff_proof(current, run) != proof
            or (head and source.get("expected_source_sha") != head)
            or site.repository_mutations.filter(run_id=run.run_id).exists()
            or site.operations.filter(generation=site.generation, action__in=("workflow", "setup", "publish", "merge"),
                                      state__in=("pending", "running", "queued", "unknown", "awaiting_approval")).exists()):
        return None
    latest = ContentFactoryRun.objects.filter(
        _current_run_scope_filter(site), organization_id=site.organization_id,
        workflow="article_system_setup").order_by("-created_at", "-pk").values_list("pk", flat=True).first()
    return proof if latest == run.pk else None


def _setup_proof(op, run):
    from .website_staff_fixing import active, record, repair_exhausted

    receipt = _map(op.receipt)
    staff = record(op) or {}
    if (op.action != "prepare" or op.state != "needs_attention" or op.next_attempt_at
            or receipt.get("status") != "staff_fixing" or not active(op) or _pending(receipt)
            or run.workflow != "article_system_setup"
            or staff.get("run_id") != run.run_id
            or run.run_id not in {receipt.get("child_run_id"), receipt.get("setup_run_id")}):
        return None
    if run.status == "awaiting_approval":
        return _capture_rejection(op, run, staff)
    if run.status not in {"blocked", "failed"}:
        return None
    exhausted = repair_exhausted(run.result)
    if (exhausted and staff.get("repair_stop") == exhausted["stop"]
            and type(exhausted.get("rounds")) is int and exhausted["rounds"] > 0):
        return [str(op.pk), staff["since"], exhausted["stop"]]
    # Private setup may use a terminal team-owned stop instead of a legacy repair
    # receipt. Only a current, enrolled worker observation can establish it.
    hold = _map(receipt.get("adapter_hold"))
    if hold and hold.get("reason") in {"original_failed", "verification_failed", "capacity_exhausted",
                                       "missing_assets", "missing_dependencies", "service_unavailable", "unsupported"}:
        projection = _map(_map(run.result).get("delivery_v1"))
        progress = _map(projection.get("adapter_progress_v1"))
        outcome = _map(progress.get("outcome"))
        latest = _map(projection.get("latest"))
        generation = progress.get("generation")
        reason = hold["reason"]
        scope = _map(latest.get("scope"))
        request = _map(run.run_request)
        # Enrollment belongs to the server's workflow reservation. A worker
        # request cannot self-enroll by echoing private setup flags.
        workflow = op.connection.operations.filter(
            pk=request.get("operation_id"), generation=op.generation, action="workflow").first()
        enrollment = _map(getattr(workflow, "payload", None))
        if (projection.get("enrolled") is True and type(generation) is int and generation == run.result.get("generation")
                and latest.get("execution") == [generation, run.result.get("state_version")]
                and scope and progress.get("scope") == _digest(scope)
                and all(request.get(k) == v for k, v in scope.items() if k not in {"domain", "github_repo"})
                and workflow and workflow.state not in {"cancelled", "deleted", "denied"}
                and enrollment.get("private_setup_review_v2") is True
                and enrollment.get("adapter_pool") == "astra-private-v2"
                and enrollment.get("run_id") == run.run_id and type(request.get("operation_attempt")) is int
                and enrollment.get("attempt") == request["operation_attempt"]
                and type(outcome.get("progress")) is int and 0 < outcome["progress"] < 100
                and outcome.get("checkpoint") in {"discovery", "original", "editing", "verification"}
                and outcome.get("owner") == "team" and outcome.get("next_action") == "none"
                and outcome.get("stage") in {"preparation", "original", "editing", "verification", "review"}
                and reason == outcome.get("reason") == staff.get("repair_stop")
                and progress.get("binding") == _digest([latest["scope"], run.run_id, generation, outcome])
                and hold.get("key") == _digest([run.run_id, progress["binding"], reason])
                and hold.get("attempt") == op.payload.get("attempt")):
            return [str(op.pk), staff["since"], hold["key"]]
    return None


def _incident(site, run, op=None, *, shadow_since=None):
    """Bind to a single saved generation, worker and failure, with no page content."""
    from .founder_journey import is_hidden_run, is_retrying
    from .founder_journey_alerts import is_scheduler_run
    from .founder_test_orgs import is_test_org
    from .hosted_quality_alerts import _held_review
    from .hosted_quality_state import staff_fixing
    from .run_ownership import user_stop_intent
    from .website_connections import scoped_run_contract
    from .website_operations import deletion_epoch, workflow_operation_state

    target = _target()
    since = shadow_since or (target and target[1])
    if (not since or not site or not run or site.state != "connected"
            or run.organization_id != site.organization_id or run.created_at < since
            or is_test_org(site.organization_id) or is_scheduler_run(run) or is_hidden_run(run)
            or is_retrying(run) or user_stop_intent(run) or _pending(_map(run.result))):
        return None
    source = scoped_run_contract(run)
    if (type(source.get("connection_generation")) is not int
            or type(source.get("deletion_epoch", 0)) is not int
            or source.get("website_connection_id") != str(site.pk)
            or source.get("connection_generation") != site.generation
            or source.get("deletion_epoch", 0) != deletion_epoch(site)):
        return None
    if op:
        if op.connection_id != site.pk or op.generation != site.generation:
            return None
        kind = "handoff" if _map(op.receipt).get("status") == "handoff_prepared" else "setup"
        proof = _handoff_incident(op, run, source) if kind == "handoff" else _setup_proof(op, run)
        if not proof:
            return None
    else:
        if (run.approval_state in {"approved", "denied"} or not staff_fixing(_map(run.result).get("article_preview_quality"))
                or run.status in {"failed", "blocked"} and workflow_operation_state(run) == "running"):
            return None
        proof = _held_review(run)
        if not proof or proof[0] != "article_quality_review_required":
            return None
        kind = "preview"
    return {"version": 1, "kind": kind, "organization": str(site.organization_id),
            "connection": str(site.pk), "generation": site.generation, "deletion_epoch": deletion_epoch(site),
            "owner": target[0] if target else None, "run": run.pk, "proof": _digest([run.run_id, proof])}


def _key(incident):
    # A recipient change fences the old row. It cannot trigger a second notice
    # for an already sent or ambiguous post.
    return PREFIX + _digest({k: v for k, v in incident.items() if k != "owner"})


def _reserve(site, run, op=None):
    incident = _incident(site, run, op)
    if incident:
        WebsiteConnectionOperation.objects.get_or_create(
            idempotency_key=_key(incident),
            defaults=dict(action=ACTION, connection=site, generation=site.generation, state="roo_queued",
                          payload=incident, receipt={}, next_attempt_at=timezone.now()))


def _setup_run_id(op):
    from .website_staff_fixing import record
    receipt = _map(op.receipt)
    if receipt.get("status") == "handoff_prepared":
        return _map(receipt.get("content_files")).get("run_id")
    return (record(op) or {}).get("run_id")


def reserve_setup(op):
    """Run only after the saved prepare claim wins. Never change the preparation."""
    from workflow_runs.models import ContentFactoryRun
    if not _target() or op.state != "needs_attention" or not _setup_run_id(op):
        return
    try:
        with transaction.atomic():
            run = ContentFactoryRun.objects.filter(organization_id=op.connection.organization_id,
                                                    run_id=_setup_run_id(op)).first()
            _reserve(op.connection, run, op)
    except Exception:
        logger.error("articles_roo_setup_reservation_failed")


def reserve_preview(run):
    """Reserve a private notice independently of the general ops-channel switch."""
    from .models import OrganizationContentConfig

    if not _target() or not _map(_map(getattr(run, "result", None)).get("article_preview_quality")).get("self_heal_exhausted"):
        return
    try:
        with transaction.atomic():
            config = OrganizationContentConfig.objects.select_related("website_connection").filter(
                organization_id=run.organization_id).first()
            if config:
                _reserve(config.website_connection, run)
    except Exception:
        logger.error("articles_roo_preview_reservation_failed")


def _current(row):
    """Read the current tenant, authority, source and hold again at delivery."""
    from workflow_runs.models import ContentFactoryRun
    from .models import OrganizationContentConfig
    from .website_journey import current_operation

    payload = _map(row.payload)
    if row.idempotency_key != _key(payload) or row.generation != row.connection.generation:
        return False
    if not OrganizationContentConfig.objects.filter(organization_id=row.connection.organization_id,
                                                      website_connection_id=row.connection_id).exists():
        return False
    if payload.get("kind") == "recovery":
        from .article_recovery import current_incident
        return current_incident(row)
    run = ContentFactoryRun.objects.filter(pk=payload.get("run"), organization_id=row.connection.organization_id).first()
    op = current_operation(row.connection) if payload.get("kind") in ("setup", "handoff") else None
    return payload == _incident(row.connection, run, op)


def _client():
    from slack_sdk import WebClient
    from integrations.services.slack import SlackService

    return WebClient(token=SlackService.get_client().token, timeout=5, retry_handlers=[])


def _open(client, user):
    from integrations.services.slack_roo import public_roo_target

    target = public_roo_target()
    auth = client.auth_test()
    if not target or auth.get("ok") is not True or (auth.get("team_id"), auth.get("user_id")) != target:
        raise ValueError("Roo identity unavailable")
    opened = client.conversations_open(users=[user], return_im=True)
    channel = _map(opened.get("channel"))
    if (opened.get("ok") is not True or not re.fullmatch(r"D[A-Z0-9]{8,}", str(channel.get("id")))
            or channel.get("user") != user or channel.get("is_im") is not True):
        raise ValueError("Private destination unavailable")
    return channel["id"]


def _change(row, state, **receipt):
    """Compare the attempt and phase before each effect. Sending is never reclaimed."""
    now = timezone.now()
    retry = state == "roo_queued" and row.attempts < MAX_ATTEMPTS
    if not retry and state == "roo_queued":
        state = "roo_exhausted"
    query = WebsiteConnectionOperation.objects.filter(pk=row.pk, action=ACTION, generation=row.generation,
        idempotency_key=row.idempotency_key, state=row.state, attempts=row.attempts)
    if state == "roo_sending":
        query = query.filter(payload=row.payload, connection_id=row.connection_id,
                             connection__state="connected", connection__generation=row.generation)
    changed = query.update(
            state=state, receipt=receipt, next_attempt_at=now + timedelta(minutes=row.attempts) if retry else None,
            updated_at=now)
    if not changed:
        return "lost_claim"
    row.state = state
    return state


def _advance(pk, now):
    from slack_sdk.errors import SlackApiError

    with transaction.atomic():
        row = WebsiteConnectionOperation.objects.select_for_update().filter(
            pk=pk, action=ACTION, state__in=WAITING, next_attempt_at__lte=now,
            idempotency_key__startswith=PREFIX).first()
        if not row:
            return "skipped"
        if row.attempts >= MAX_ATTEMPTS:
            return _change(row, "roo_exhausted")
        row.state, row.attempts = "roo_checking", row.attempts + 1
        row.next_attempt_at = now + timedelta(minutes=5)
        row.save(update_fields=["state", "attempts", "next_attempt_at", "updated_at"])
    try:
        if not _current(row):
            return _change(row, "roo_fenced")
        recipient = _recipient(row.payload["owner"])
        if not recipient:
            return _change(row, "roo_queued")
        client = _client()
        channel = _open(client, recipient)
        # Re-read authority after remote calls, without holding locks over I/O.
        row.connection.refresh_from_db()
        if not _current(row) or recipient != _recipient(row.payload["owner"]):
            return _change(row, "roo_fenced")
    except Exception:
        return _change(row, "roo_queued")
    if _change(row, "roo_sending") != "roo_sending":
        return "lost_claim"
    detail = ""
    if row.payload["kind"] == "recovery":
        detail = (f" Check {row.payload['stage']} for {row.payload['category']} "
                  "and confirm the signed-out inputs.")
    text = (f"{REASONS[row.payload['kind']]}{detail} Inspect startup {row.payload['organization']} "
            f"and run record {row.payload['run']} in the staff console. Check the rendered preview before retrying.")
    from .article_recovery import enabled as recovery_enabled
    if recovery_enabled(row.payload["organization"]):
        text += f" Reference {row.idempotency_key[-12:]}."
    try:
        reply = client.chat_postMessage(channel=channel, text=text, mrkdwn=False, unfurl_links=False, unfurl_media=False,
                                        client_msg_id=str(uuid5(NAMESPACE_URL, row.idempotency_key)))
        ts = reply.get("ts")
        if (reply.get("ok") is True and reply.get("channel") == channel and isinstance(ts, str)
                and re.fullmatch(r"[0-9]{8,16}\.[0-9]{1,12}", ts)):
            return _change(row, "roo_sent", acknowledgement=_digest([channel, ts]), at=timezone.now().isoformat())
    except SlackApiError as exc:
        if exc.response.get("error") == "ratelimited":
            return _change(row, "roo_queued")
    except Exception:
        pass
    return _change(row, "roo_unknown")


def _shadow_counts(limit):
    """Read only recent potential holds. Never resolve the recipient or enqueue work."""
    from django.db.models import Q
    from workflow_runs.models import ContentFactoryRun
    from .founder_journey_alerts import ARTICLE_WORKFLOWS
    from .models import OrganizationContentConfig
    from .website_journey import current_operation

    since = _since()
    candidates = ContentFactoryRun.objects.filter(
        Q(workflow="article_system_setup", status__in=["failed", "blocked", "awaiting_approval"]) |
        Q(workflow__in=ARTICLE_WORKFLOWS, result__article_preview_quality__self_heal_exhausted=True),
        created_at__gte=since, organization_id__isnull=False).order_by("-created_at", "-pk")
    counts = {"shadow": True, "sampled": 0, "setup": 0, "preview": 0}
    for run in candidates[:min(limit or 10, 10)]:
        counts["sampled"] += 1
        config = OrganizationContentConfig.objects.filter(organization_id=run.organization_id).select_related(
            "website_connection").only("website_connection").first()
        if not config or not config.website_connection_id:
            continue
        site = config.website_connection
        op = current_operation(site) if run.workflow == "article_system_setup" else None
        incident = _incident(site, run, op, shadow_since=since)
        if incident:
            counts[incident["kind"]] = counts.get(incident["kind"], 0) + 1
    return counts


def sweep(now=None, limit=None):
    """Deliver only private notices, with bounded retries before posting."""
    if _shadow():
        return _shadow_counts(limit)
    if not _target():
        return {"skipped": "flag_off"}
    start, now = monotonic(), now or timezone.now()
    due = WebsiteConnectionOperation.objects.filter(action=ACTION, state__in=WAITING,
        idempotency_key__startswith=PREFIX, next_attempt_at__lte=now).order_by("next_attempt_at", "pk")
    counts = {}
    for pk in due.values_list("pk", flat=True)[:min(limit or 10, 10)]:
        if monotonic() - start > 20:
            break
        try:
            state = _advance(pk, now)
        except Exception:
            state = "error"
        counts[state] = counts.get(state, 0) + 1
        if state in {"roo_exhausted", "roo_unknown", "lost_claim", "error"}:
            logger.warning("article_roo_delivery outcome=%s", state)
    return counts


def notice_state(row):
    """Distinguish a queued or in-flight request from delivery or uncertainty."""
    if row.state == "roo_sent" and re.fullmatch(r"[0-9a-f]{64}", str(_map(row.receipt).get("acknowledgement"))):
        return "acknowledged"
    if ((row.state in WAITING and row.next_attempt_at is not None)
            or (row.state == "roo_sending" and row.updated_at >= timezone.now() - timedelta(minutes=5))):
        return "queued"
    return "paused"


def delivery_status(*, site=None, run=None, op=None):
    """Read the current, scoped notice without triggering delivery."""
    from workflow_runs.models import ContentFactoryRun
    from .website_journey import current_operation

    if not _target():
        return None
    try:
        if op:
            site = op.connection
            run = ContentFactoryRun.objects.filter(organization_id=site.organization_id,
                                                    run_id=_setup_run_id(op)).first()
        if not site or not run or not (run.status in {"blocked", "failed"}
                                      or run.workflow == "article_system_setup" and run.status == "awaiting_approval"
                                      or _map(_map(run.result).get("article_preview_quality")).get("self_heal_exhausted")):
            return None
        if run.workflow == "article_system_setup":
            current = current_operation(site)
            # A winning lease persists via QuerySet.update, so its in-memory
            # timestamp can lag. Require the actual saved stop to still match.
            if (not current or op and (current.pk != op.pk or current.receipt != op.receipt
                                       or current.state != op.state)):
                return None
            op = current
        incident = _incident(site, run, op)
        if not incident:
            return None
        row = WebsiteConnectionOperation.objects.filter(
            connection_id=site.pk, generation=site.generation, idempotency_key=_key(incident),
            action=ACTION).first()
        if not row or row.payload != incident or not _current(row):
            return None
        return {"state": notice_state(row), "reference": row.idempotency_key[-12:]}
    except Exception:
        logger.warning("article_roo_acknowledgement_unavailable")
        return None


def acknowledged(*, site=None, run=None, op=None):
    """Return true only for an acknowledged current delivery."""
    return _map(delivery_status(site=site, run=run, op=op)).get("state") == "acknowledged"
