"""Pause both article schedulers and allow a fresh, same-site owner opt-in."""
from datetime import timedelta

from django.core import signing
from django.db import transaction
from django.utils import timezone

from organizations.models import Organization
from .activation import live_deployment_verified
from .models import ResearchAutomation
from .website_connections import contract_for, observed_source_sha
from .website_contract import WebsiteAuthorityError, connection_contract, evidence_digest
from .website_models import WebsiteConnection

SALT = "articles-resume-schedules-v1"


def _last(config, company_id, user):
    site = config.website_connection
    return site.operations.filter(action="reset", generation=site.generation,
        payload__requested_by_user_id=str(user.pk), payload__company_id=str(company_id),
        payload__recheck=True).first()


def _rows(config, *, lock=False):
    rows = ResearchAutomation.objects.filter(organization_id=config.organization_id).order_by("pk")
    return rows.select_for_update() if lock else rows


def _fingerprint(row):
    return evidence_digest({"id": str(row.pk), "updated": row.updated_at.isoformat(),
        "user": str(row.user_id), "channel": str(row.notification_channel_id),
        "timezone": row.timezone, "frequency": row.frequency_per_day, "times": row.local_send_times})


def snapshot(config, *, company_id, user, lock=False):
    """Distinguish an earlier hold on retry from a schedule the user already paused."""
    previous = _last(config, company_id, user)
    kept = previous.payload.get("held_schedule", {}) if previous and not previous.payload.get("schedule_restored") else {}
    active = {}
    for row in _rows(config, lock=lock):
        fingerprint = _fingerprint(row)
        if row.status == "active" or (row.status == "paused" and
                kept.get("research", {}).get(str(row.pk)) == fingerprint):
            active[str(row.pk)] = fingerprint
    return {"auto_publish": bool(config.auto_publish or kept.get("auto_publish")),
        "daily_discovery_enabled": bool(config.daily_discovery_enabled or kept.get("daily_discovery_enabled")),
        "research": active, "moved": bool(kept.get("moved")),
        "route": kept.get("route") or ""}


def pause(config, schedule):
    """Only pause active jobs. Keep prior manually paused jobs out of the restore set."""
    now = timezone.now()
    selected = _rows(config, lock=True).filter(pk__in=list(schedule["research"]))
    selected.filter(status="active").update(status="paused", updated_at=now)
    schedule["research"] = {str(row.pk): _fingerprint(row) for row in selected.filter(status="paused")}


def _offer(config, operation, *, can_publish):
    if not operation or operation.payload.get("schedule_restored"):
        return None
    held = operation.payload.get("held_schedule") or {}
    rows = list(_rows(config).filter(pk__in=list(held.get("research", {}))).select_related("notification_channel"))
    matching = [row for row in rows if row.status == "paused"
        and _fingerprint(row) == held["research"][str(row.pk)]
        and row.notification_channel.consent_state == "active" and row.notification_channel.delivery_enabled
        and row.notification_channel.organization_id == config.organization_id]
    effects = {"autoPublish": bool(held.get("auto_publish") and not config.auto_publish),
        "dailyDiscovery": bool(held.get("daily_discovery_enabled") and not config.daily_discovery_enabled),
        "researchSchedules": len(matching)}
    if not any(effects.values()):
        return None
    source = operation.payload["source"]
    moved = bool(operation.payload.get("destination") or held.get("moved"))
    projection = {**effects, "canRestore": False, "resetId": str(operation.pk), "moved": moved}
    site = config.website_connection
    if (not can_publish or moved or not site.verified_sha or config.daily_discovery_enabled or config.auto_publish
            or len(matching) != len(held.get("research", {})) or _rows(config).filter(status="active").exists()
            or any(source.get(field) != value for field, value in contract_for(site).items()
                   if field != "connection_generation")
            or source["site_url"] != site.site_url or source["installation_id"] != site.installation_id
            or (observed_source_sha(site) or site.verified_sha) != site.verified_sha):
        return projection
    target = site.targets.filter(generation=site.generation, target_key=config.default_publish_target_id,
        source_sha=site.verified_sha).first()
    route = held.get("route") or source.get("route")
    if (not target or not route or route != (target.contract.get("route_path") or target.contract.get("public_path"))
            or not live_deployment_verified(site, target)):
        return projection
    digest = evidence_digest({"effects": projection, "source": contract_for(site), "schedule": held,
        "revision": site.configuration_version, "sha": site.verified_sha, "target": target.contract,
        "updated": config.updated_at.isoformat()})
    return {**projection, "canRestore": True, "token": signing.TimestampSigner(salt=SALT).sign(digest)}


def project(config, *, company_id, user, can_publish):
    """Only the connecting owner receives a scope-bound confirmation token."""
    return _offer(config, _last(config, company_id, user), can_publish=can_publish)


def restore(config, *, context, user, data):
    """No automatic opt-in on reconnect. No website write, backfill or schedule creation."""
    from .website_reset import _changed, blocker, verify_repository_access
    from .website_journey import journey_for_context
    from .website_source_sync import read_head
    token = data.get("reset_review")
    if (not isinstance(token, str) or len(token) > 256 or data.get("confirmed") is not True
            or "review_only" in data or "destination" in data):
        raise _changed()
    try:
        approved = signing.TimestampSigner(salt=SALT).unsign(token, max_age=timedelta(minutes=15))
    except signing.BadSignature as exc:
        raise _changed() from exc
    site = config.website_connection
    current = _last(config, context.company.pk, user)
    if (not current or str(current.pk) != data.get("restore_schedule") or blocker(site, user)
            or connection_contract(data) != connection_contract(contract_for(site))
            or str(data.get("configuration_revision")) != str(site.configuration_version)):
        raise _changed()
    if current.payload.get("schedule_restored") == approved:
        return current
    # Obtain provider evidence outside the lock, then bind the local target and preferences again.
    grant = verify_repository_access(user=user, repo=site.github_repo, organization=site.organization,
        repository_id=site.repository_id)
    if str(grant["installation_id"]) != site.installation_id or grant["github_repo"] != site.github_repo:
        raise _changed()
    fresh = journey_for_context(context, config)
    head = read_head(site)
    if not fresh["capabilities"]["canPublishArticle"] or not head:
        raise WebsiteAuthorityError("website_operation_changed", "Check publishing before resuming schedules.")
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=config.organization_id)
        config = type(config).objects.select_for_update().get(pk=config.pk)
        active = WebsiteConnection.objects.select_for_update().get(pk=site.pk)
        if config.website_connection_id != active.pk or blocker(active, user) or active.verified_sha != head:
            raise _changed()
        config.website_connection = active
        op = _last(config, context.company.pk, user)
        if not op or current.pk != op.pk:
            raise _changed()
        if op.payload.get("schedule_restored") == approved:
            return op
        ids = list(op.payload["held_schedule"].get("research", {}))
        rows = _rows(config, lock=True).filter(pk__in=ids)
        list(rows.select_related("notification_channel"))
        offer = _offer(config, op, can_publish=True)
        if not offer or not offer["canRestore"] or signing.TimestampSigner(salt=SALT).unsign(offer["token"]) != approved:
            raise _changed()
        now = timezone.now()
        config.auto_publish = offer["autoPublish"]
        config.daily_discovery_enabled = offer["dailyDiscovery"]
        config.save(update_fields=["auto_publish", "daily_discovery_enabled", "updated_at"])
        rows.update(status="active", last_scheduled_for_at=now, updated_at=now)
        op.payload = {**op.payload, "schedule_restored": approved}
        op.receipt = {**op.receipt, "schedules_paused": False, "schedules_restored": True}
        op.save(update_fields=["payload", "receipt", "updated_at"])
        return op
