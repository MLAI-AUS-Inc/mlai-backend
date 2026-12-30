"""Bind provisional dispatch-token runs to their real Content Factory run ids.

When a Content Factory dispatch response is lost (read timeout, dropped
connection) and the by-key lookup cannot immediately resolve it, mlai creates a
provisional ContentFactoryRun whose ``run_id`` IS the dispatch idempotency key
(``client_request_id``) instead of inventing an untraceable ``vibe-marketing-*``
id. The first signal that carries the real remote run_id — a callback stamped
with ``client_request_id`` or a poll-time key lookup — binds the provisional
record to the real run so the two never diverge into a ghost pair.

``ContentFactoryRun.run_id`` is a unique CharField, not the primary key
(``ContentFactoryRunStep`` FKs the integer pk), so the bind is a single in-place
rename that keeps steps, pk, and history intact.
"""
import logging
from copy import deepcopy

from django.db import transaction

from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus
from content_factory.editorial_run_state import BRIEF_KEYS, merge_editorial_run_snapshot
from content_factory.research_delivery import DELIVERY_KEY
from content_factory.vibe_marketing_workflows import ARTICLE_WORKFLOWS, RETIRED_WORKFLOWS

logger = logging.getLogger(__name__)


def run_is_dispatch_token_keyed(run) -> bool:
    """True for a provisional run still keyed by its dispatch token: the local
    run_id equals the client_request_id the dispatch was sent with."""
    if run is None:
        return False
    run_request = run.run_request if isinstance(run.run_request, dict) else {}
    token = str(run_request.get("client_request_id") or "").strip()
    return bool(token and token == str(run.run_id or "").strip())


def _reviewed_signal_allowed(run, payload):
    """A reviewed callback may only attach to its own durable, unrefunded reservation."""
    saved = run.run_request if run and isinstance(run.run_request, dict) else {}
    incoming = payload.get("run_request") if isinstance(payload.get("run_request"), dict) else {}
    keys = (saved.get("client_request_id"), incoming.get("client_request_id"), payload.get("client_request_id"))
    if not any(str(value or "").startswith("reviewed:") for value in keys):
        return True
    if (not run or not (saved.get("reviewed_research") or saved.get("reviewed_instructions"))
            or any(key and key != keys[0] for key in keys)
            or (run.status == ContentFactoryRunStatus.FAILED and run.current_step == "dispatch_failed")):
        return False
    workflows = ARTICLE_WORKFLOWS if run.workflow in ARTICLE_WORKFLOWS else {run.workflow}
    for source in (payload, incoming):
        if (source.get("domain") and source["domain"] != run.domain
                or source.get("workflow") and (not isinstance(source["workflow"], str)
                                               or source["workflow"] not in workflows)):
            return False
    return all(incoming[key] == saved.get(key) for key in (
        "reviewed_instructions", "reviewed_research", "source_run_id", "topic_candidate_id",
        "requested_topic_count", "content_island_slug", "custom_topic_keyword",
    ) if key in incoming)


def bind_dispatch_token_run(*, client_request_id, remote_run_id, authenticated_payload=None):
    """Bind the provisional run keyed by ``client_request_id`` to ``remote_run_id``.

    Returns the bound run, or None when there is nothing to bind. When a run
    row for the real id already exists (a callback materialized it before the
    bind), the provisional placeholder's request payload (billing lineage,
    client_request_id) is merged into it and the placeholder is deleted —
    keeping exactly one local record per remote run. Conflicting editorial
    identity leaves both records intact and returns None; callers retain their
    existing best-effort callback/poll behavior, not new publication authority.
    """
    token = str(client_request_id or "").strip()
    real = str(remote_run_id or "").strip()
    if not token or not real or token == real:
        return None
    try:
        with transaction.atomic():
            token_run = (
                ContentFactoryRun.objects.select_for_update().filter(run_id=token).first()
            )
            if token_run is None or not run_is_dispatch_token_keyed(token_run):
                return None
            # A proven unstarted reviewed request has already been released or
            # refunded. A late callback cannot turn it into new work.
            if not _reviewed_signal_allowed(token_run, authenticated_payload or {}):
                return None
            # A frozen receipt names the run and its candidates. Rebinding it
            # would either erase evidence or associate it with the wrong run.
            if isinstance(token_run.result, dict) and DELIVERY_KEY in token_run.result:
                return None
            existing_real = ContentFactoryRun.objects.select_for_update().filter(run_id=real).first()
            if existing_real is not None:
                real_org = getattr(existing_real, "organization_id", None)
                token_org = getattr(token_run, "organization_id", None)
                if ((real_org is not None and token_org is not None and real_org != token_org)
                        or (existing_real.domain and token_run.domain
                            and existing_real.domain.lower().strip() != token_run.domain.lower().strip())):
                    return None
                _merge_provisional_into_real(token_run, existing_real)
                token_run.delete()
                logger.warning(
                    "content_factory_dispatch_token_merged token=%s run_id=%s",
                    token,
                    real,
                )
                _rebind_billing_job(token, real)
                return existing_real
            token_run.run_id = real
            if token_run.status != ContentFactoryRunStatus.CANCELLED:
                # The provisional record carries a blocked "dispatch unconfirmed"
                # verdict; reset to queued so the next remote sync/callback is
                # authoritative (local FAILED/BLOCKED otherwise refuses remote
                # RUNNING states). One that was stopped stays stopped.
                token_run.status = ContentFactoryRunStatus.QUEUED
                token_run.current_step = "queued"
                token_run.error = ""
                token_run.result = {}
            token_run.save(update_fields=["run_id", "status", "current_step", "error", "result", "updated_at"])
        logger.warning(
            "content_factory_dispatch_token_bound token=%s run_id=%s workflow=%s",
            token,
            real,
            token_run.workflow,
        )
        _rebind_billing_job(token, real)
        return token_run
    except Exception:  # pragma: no cover - binding must never break callback/poll ingestion
        logger.warning(
            "content_factory_dispatch_token_bind_failed token=%s run_id=%s",
            token,
            real,
            exc_info=True,
        )
        return None


def reserve_portable_dispatch_intent(*, organization, workflow, actor_id, payload):
    """Persist admitted draft intent before a worker can mirror its first status."""
    from .portable_drafts import PORTABLE_DISPATCH_RESERVATION, original_portable_run
    from .website_contract import WebsiteAuthorityError
    key = str(payload.get("client_request_id") or "").strip()
    if not key or workflow not in {"article_generation", "direct_generate", "confirmed_topic"}:
        raise WebsiteAuthorityError("portable_dispatch_intent_changed", "This draft request is no longer current. Start a new reviewed attempt.")
    intent = {**deepcopy(payload), PORTABLE_DISPATCH_RESERVATION: True, "dispatch_pending_resolution": True,
        "roo_points_dispatch_actor_id": actor_id}
    with transaction.atomic():
        run = ContentFactoryRun.objects.select_for_update().filter(
            organization=organization, domain=organization.domain,
            run_request__client_request_id=key,
        ).exclude(run_id=key).first()
        created = False
        if run is None:
            run, created = ContentFactoryRun.objects.select_for_update().get_or_create(run_id=key, defaults={
                "organization": organization, "domain": organization.domain, "workflow": workflow,
                "slack_user_id": actor_id, "github_repo": "", "status": ContentFactoryRunStatus.QUEUED,
                "current_step": "queued", "run_request": intent,
            })
        saved = run.run_request or {}
        identity_fields = ("client_request_id", "topic", "target_keyword", "source_run_id", "author_id", "editorial_brief",
                           "reviewed_instructions")
        if (not key or not original_portable_run(run) or run.organization_id != organization.pk
                or run.workflow not in {"article_generation", "direct_generate", "confirmed_topic"}
                # A worker snapshot may omit its observational Slack identity.
                # The backend-owned request metadata retains the original actor.
                or saved.get("roo_points_dispatch_actor_id", run.slack_user_id) != actor_id
                or (not created and run.run_id == key and (run.status not in {ContentFactoryRunStatus.QUEUED, ContentFactoryRunStatus.BLOCKED}
                    or not saved.get(PORTABLE_DISPATCH_RESERVATION) or not saved.get("dispatch_pending_resolution")))
                or any(saved.get(field) != payload.get(field) for field in identity_fields)):
            raise WebsiteAuthorityError("portable_dispatch_intent_changed", "This draft request is no longer current. Start a new reviewed attempt.")
    return run


def bind_portable_dispatch_snapshot(*, remote_run_id, payload):
    """Adopt a worker identity only after validating its reserved portable scope."""
    from .portable_drafts import PORTABLE_DISPATCH_RESERVATION, portable_dispatch_snapshot_allowed, portable_run_update_allowed
    request = payload.get("run_request") if isinstance(payload, dict) else None
    key = str(request.get("client_request_id") or "").strip() if isinstance(request, dict) else ""
    if not key:
        return None
    with transaction.atomic():
        original = ContentFactoryRun.objects.select_for_update().filter(run_id=key).first()
        if (original and original.workflow == "auto_discovery" and original.run_request.get("reviewed_research")
                and key.startswith("reviewed:") and original.run_request.get("dispatch_pending_resolution")
                and payload.get("domain") == original.domain and payload.get("workflow") == original.workflow
                and _reviewed_signal_allowed(original, payload)):
            # The first research snapshot may also beat the POST acknowledgement.
            return bind_dispatch_token_run(client_request_id=key, remote_run_id=remote_run_id,
                                           authenticated_payload=payload)
        if not portable_dispatch_snapshot_allowed(original, remote_run_id, payload):
            return None
        existing = ContentFactoryRun.objects.select_for_update().filter(run_id=remote_run_id).first()
        if existing is not None and (existing.organization_id != original.organization_id
                or not portable_run_update_allowed(existing, payload)):
            return None
        bound = bind_dispatch_token_run(client_request_id=key, remote_run_id=remote_run_id)
        if bound is not None:
            bound.run_request = dict(bound.run_request or {})
            bound.run_request.pop(PORTABLE_DISPATCH_RESERVATION, None)
            bound.run_request.pop("dispatch_pending_resolution", None)
            bound.run_request.pop("pending_billing_refund", None)
            bound.save(update_fields=["run_request", "updated_at"])
        return bound


def require_our_article(run, payload):
    """What the writer says about an article counts only when we asked for that article, and only as we asked for it.

    Every article is reserved here before the writer hears of it. A run that we don't know was changed, paid back or
    deleted meanwhile, and the writer stops on this refusal.
    """
    from .portable_drafts import original_portable_run, portable_run_update_allowed
    from .website_contract import WebsiteAuthorityError
    if run is None:
        ours = payload.get("workflow") not in ARTICLE_WORKFLOWS | RETIRED_WORKFLOWS
    else:
        ours = (run.workflow not in ARTICLE_WORKFLOWS or not original_portable_run(run)
                or portable_run_update_allowed(run, payload))
    if not ours or not _reviewed_signal_allowed(run, payload):
        raise WebsiteAuthorityError("portable_dispatch_intent_changed", "This draft request is no longer current. Start a new reviewed attempt.")


def _merge_provisional_into_real(token_run, real_run) -> None:
    """Copy what only the provisional record knows (the dispatch payload with
    its billing lineage) onto the callback-materialized run, without touching
    remote-authoritative fields."""
    update_fields = []
    token_request = token_run.run_request if isinstance(token_run.run_request, dict) else {}
    real_request = real_run.run_request if isinstance(real_run.run_request, dict) else {}
    has_editorial_decision = any(
        key in request and request[key] is not None
        for request in (token_request, real_request) for key in BRIEF_KEYS
    )
    reviewed = token_request.get("reviewed_instructions") or token_request.get("reviewed_research")
    if reviewed:
        from .editorial_run_state import EditorialRunConflict
        if (real_request.get("client_request_id") not in (None, "", token_request["client_request_id"])
                or (real_run.workflow and token_run.workflow != real_run.workflow
                    and not {real_run.workflow, token_run.workflow} <= ARTICLE_WORKFLOWS)):
            raise EditorialRunConflict("The worker run does not belong to the reviewed order")
    if has_editorial_decision or reviewed:
        snapshot = merge_editorial_run_snapshot(
            {"workflow": token_run.workflow, "domain": token_run.domain, "run_request": token_request},
            {"workflow": real_run.workflow or token_run.workflow,
             "domain": real_run.domain or token_run.domain, "run_request": real_request},
        )
        # Preserve token-only dispatch/billing context as well as remote-only
        # fields, after checking the immutable brief and key for conflicts.
        merged_request = {**deepcopy(token_request), **snapshot["run_request"]}
        if reviewed:
            from .service_views import _merge_django_owned_run_request
            merged_request = _merge_django_owned_run_request(token_request, merged_request)
        merged_request.pop("editorialBrief", None)
        if merged_request != real_run.run_request:
            real_run.run_request = merged_request
            update_fields.append("run_request")
    elif not real_run.run_request and token_run.run_request:
        real_run.run_request = deepcopy(token_run.run_request)
        update_fields.append("run_request")
    for field in ("workflow", "domain", "github_repo", "slack_user_id"):
        if not getattr(real_run, field) and getattr(token_run, field):
            setattr(real_run, field, getattr(token_run, field))
            update_fields.append(field)
    if update_fields:
        update_fields.append("updated_at")
        real_run.save(update_fields=update_fields)


def _rebind_billing_job(token: str, real: str) -> None:
    """The web billing carrier (ContentFactoryJob) may have been stamped under
    the token id at dispatch time; move it to the real run id so the charge
    stays discoverable (revision flow reads it by run-id lineage)."""
    try:
        from content_factory.job_mirror import mirror_jobs_to_runs
        from content_factory.models import ContentFactoryJob

        if not ContentFactoryJob.objects.filter(job_id=real).exists():
            ContentFactoryJob.objects.filter(job_id=token).update(job_id=real)
        # The real id's Job now owns the bound run (an orphaned token Job never
        # mirrors onto it); a full copy also clears the run's legacy_job_id.
        mirror_jobs_to_runs(ContentFactoryJob.objects.filter(job_id=real))
    except Exception:  # pragma: no cover - best-effort billing continuity
        logger.warning(
            "content_factory_dispatch_token_job_rebind_failed token=%s run_id=%s",
            token,
            real,
            exc_info=True,
        )
