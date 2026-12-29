"""Durable stop and switch commands. A slow-free switch requires a bound, no-effect stop."""
from __future__ import annotations

from datetime import timedelta
import logging
import re

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from founder_tools.services import FounderCompanyContext

from . import first_article_entitlement as grants
from .article_briefs import BriefError, _words
from .article_briefs_store import locked_briefs
from .article_publication_evidence import (
    cancellation_receipt, delivered_content, expected_article_cancellation, publication_state, run_binding, useful_delivery,
)
from .dispatch_models import ContentFactoryDispatchOutbox
from .first_article_switch_commands import same_topic
from .reviewed_lifecycle import CONTROL, ORDER, _receipt, _resolve_run, _scope, receipt
from .run_cancellation import cancellation_request_fields
from .service_capabilities import reviewed_start_enabled, writable

logger = logging.getLogger(__name__)
LEASE = timedelta(minutes=2)


def _conflict():
    raise BriefError(409, "control_changed", "Check the original order before trying again.")


def _title(action, replacement):
    if action == "stop" and replacement is None:
        return None
    if action == "switch" and isinstance(replacement, str) and "\x00" not in replacement:
        title = _words(replacement, "reviewTitle", 160)
        if any(char.isalnum() for char in title):
            return title
    raise BriefError(400, "invalid_control", "Choose one replacement title or stop the article.")


def _store(row, command, **changes):
    row.payload = {**row.payload, CONTROL: {**command, **changes}}
    row.save(update_fields=["payload", "updated_at"])


def _locked(context, user, outbox):
    row = _scope(context, user).select_for_update().filter(pk=outbox.pk).first()
    if not row or row.payload[ORDER]["product"] != "article" or context.role != "owner":
        raise BriefError(404, "request_not_found", "This request is unavailable.")
    run = _resolve_run(context, row, lock=True)
    if run is None or not run_binding(run):
        _conflict()
    return row, run


def _original_won(run):
    return run.status == "completed" or useful_delivery(run) or delivered_content(run)


def _acquire(context, user, outbox, action, title, key):
    """Hold one intent across clients, with a short renewable lease for transport only."""
    with locked_briefs(context, user, write=True) as scope:
        context = scope._context
        row, run = _locked(context, user, outbox)
        requested = {"action": action, "client_request_id": key, "title": title,
                     "run_id": run.run_id, "binding": run_binding(run)}
        command = row.payload.get(CONTROL)
        if command:
            if not all(command.get(k) == v for k, v in requested.items()):
                _conflict()
            if command["state"] == "replaced":
                child = _scope(context, user).filter(client_request_id=command["replacement_request_id"]).first()
                if not child:
                    _conflict()
                return child, None
            if command["state"] == "stopped" and action == "switch":
                return row, "restart"
            if command["state"] != "stopping":
                return row, None
        if _original_won(run):
            if command:
                _store(row, command, state="delivered")
            return row, None
        if command and (run.result or {}).get("article_cancellation_v1"):
            return row, run
        if command and row.updated_at + LEASE > timezone.now():
            return row, None
        if not command:
            # No second command may use this identity against a different run, even after a remount.
            if _scope(context, user).filter(Q(payload__reviewed_control_v1__client_request_id=key)
                                            | Q(payload__reviewed_order_v1__client_request_id=key)).exists():
                _conflict()
            offer = _receipt(context, user, row, scope._config)
            if not offer["canSwitch" if action == "switch" else "canStop"]:
                _conflict()
        if action == "switch":
            from .reviewed_orders import preflight_replacement
            request = row.payload["request"]
            if any(same_topic(title, request.get(field)) for field in ("topic", "target_keyword")):
                raise BriefError(409, "same_topic", "Choose a different topic for the replacement.")
            if (not reviewed_start_enabled("switch")
                    or not grants.next_attempt_admissible(context.organization, user, run, config=scope._config)):
                _conflict()
            preflight_replacement(context, user, row, title)
        if run.status in ("denied", "cancelled") or publication_state(run) not in ("none", "setup_only"):
            _conflict()
        _store(row, requested, state="stopping")
        return row, run


def _stop(context, user, row, run):
    from . import vibe_marketing_views as views
    command = row.payload[CONTROL]
    switching = command["action"] == "switch"
    reason, actor = ("superseded", "system") if switching else ("owner_cancelled", "owner")
    # Recovery after a lost HTTP reply can use the worker's authenticated callback.
    response = run.result if (run.result or {}).get("article_cancellation_v1") else None
    if response is None:
        if not writable():
            return False
        try:
            response = views._call_content_factory_run_action(
                run_id=run.run_id, action="cancel", workflow=run.workflow,
                payload={**cancellation_request_fields(reason, actor),
                         "expected_cancellation_v1": expected_article_cancellation(run)},
            )
        except (TimeoutError, ConnectionError):
            return False
    if not isinstance(response, dict):
        return False
    with locked_briefs(context, user, write=True) as scope:
        context = scope._context
        current, run = _locked(context, user, row)
        if current.payload.get(CONTROL) != command or run_binding(run) != command["binding"]:
            return False
        if _original_won(run):
            _store(current, command, state="delivered")
            return False
        try:
            proof = cancellation_receipt(run, response)
            status = int(response.get("content_factory_status_code") or 0)
        except (ValueError, TypeError, OverflowError):
            return False
        if proof and proof["delivered_value"] is True:
            _store(current, command, state="delivered")
            return False
        if (status == 409 or publication_state(run) not in ("none", "setup_only")
                or (proof and (proof["outcome"] != "no_article_effect" or proof["delivered_value"] is not False))):
            return False
        if switching:
            if (run.status == "cancelled" and (run.result or {}).get("cancellation_reason") not in (None, reason)):
                _store(current, command, state="failed")
                return False
            if (not proof or response.get("error") or status >= 400
                    or publication_state(run, result=response) not in ("none", "setup_only")):
                return False
            # An ordinary Stop can consume the grant once writing began. Only the bound switch
            # gives the attempt back before the existing stop handler runs.
            grants.release_entitlement(organization=context.organization, run=run, reason=reason)
            if grants.entitlement_payload(run)["entitlementStatus"] != "released":
                return False
        views._cancel_local_article_run(run=run, organization=context.organization, remote_data=response,
                                        cancellation_reason=reason, cancelled_by=actor)
        _store(current, command, state="stopped")
        row.payload = current.payload
        return switching


def _restart(context, user, row):
    from .reviewed_orders import restart_free_article
    command = row.payload[CONTROL]
    try:
        child = restart_free_article(context, user, row, command["title"], command["client_request_id"])
    except BriefError as exc:
        if exc.status >= 500:
            return receipt(context, user, row)
        # A definitive refusal is not permission to retry the replacement or spend points.
        child = None
    with locked_briefs(context, user) as scope:
        current, _ = _locked(scope._context, user, row)
        if current.payload[CONTROL] == command:
            if child:
                _store(current, command, state="replaced", replacement_request_id=child.client_request_id)
            else:
                _store(current, command, state="failed")
    return receipt(context, user, child or row)


def control_order(context, user, outbox, action, replacement, client_request_id):
    """Send only the original confirmed intent. A repeat returns its result or reconciles the same stop."""
    if not isinstance(client_request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client_request_id):
        raise BriefError(400, "invalid_key", "Use a valid request identifier.")
    title = _title(action, replacement)
    row, step = _acquire(context, user, outbox, action, title, client_request_id)
    if step == "restart" or (step is not None and _stop(context, user, row, step)):
        return _restart(context, user, row)
    return receipt(context, user, row)


def retry_controls(limit):
    """Reconcile old stop requests under the original account without changing its active startup."""
    pending = ContentFactoryDispatchOutbox.objects.filter(
        Q(payload__reviewed_control_v1__state="stopping")
        | Q(payload__reviewed_control_v1__state="stopped", payload__reviewed_control_v1__action="switch"),
        updated_at__lt=timezone.now() - LEASE,
    ).select_related("organization").order_by("updated_at", "pk")
    for row in pending[:limit]:
        try:
            meta, command = row.payload[ORDER], row.payload[CONTROL]
            user = get_user_model().objects.get(pk=meta["user_id"], is_active=True)
            profile = VibeRaisingProfile.objects.filter(user=user).first()
            company = VibeRaisingCompany.objects.get(pk=meta["company_id"], organization_id=row.organization_id,
                                                    closed_at__isnull=True)
            context = FounderCompanyContext(profile=profile, company=company, organization=row.organization)
            control_order(context, user, row, command["action"], command.get("title"), command["client_request_id"])
        except Exception:
            # A revoked account or lost connection cannot admit a replacement. Retain the pending record.
            logger.warning("reviewed_control_unresolved outbox_pk=%s", row.pk)
            ContentFactoryDispatchOutbox.objects.filter(pk=row.pk, updated_at=row.updated_at).update(updated_at=timezone.now())
