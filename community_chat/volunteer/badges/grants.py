"""The only writer of badge grant and tier rows, apart from the reviewed import.

Order in every write: catalogue and input validation, then the eligibility
filter, then the locks (the member row with a plain ``select_for_update``, then
the receipt). ``dry_run=True`` validates and checks eligibility but takes no
lock and writes nothing, so it is safe inside a ``READ ONLY`` transaction.
"""

from dataclasses import dataclass, replace
from datetime import date
from typing import Literal
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..access import community_id
from ..models import VolunteerSourceReceipt
from . import keys
from .catalogue import definition, is_inactive, tier_level
from .eligibility import INACTIVE, UNKNOWN_BADGE, ineligible_ids

MELBOURNE = ZoneInfo("Australia/Melbourne")
REVOKED_HOLD = "revoked_hold"
INACTIVE_RULE = "inactive_rule"
# Optional metadata a caller may add. Everything else is fixed by the service.
EXTRA_KEYS = frozenset({"evidence_sha256", "reviewer_id", "nominated_by", "approved_by", "awarded_on_source"})
AWARDED_ON_SOURCES = frozenset({"source", "noticed"})


@dataclass(frozen=True)
class GrantResult:
    status: Literal["created", "exists", "reactivated", "ineligible", "unknown_badge", "dry_run"]
    key: str
    reason: str | None = None
    base_status: str | None = None


class BadgeGrantError(ValueError):
    """A caller passed invalid grant input. Rules and commands must fix the input."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _public_evidence_url(value):
    from ..profile_progression import public_evidence_url

    return public_evidence_url(value)


def _short_scalar(value):
    return value is None or isinstance(value, (bool, int)) or (isinstance(value, str) and len(value) <= 200)


def _validate(badge_id, *, source, awarded_on, evidence_ref, public_reason, public_url,
              rule_id, rule_version, extra):
    if source not in keys.ENGINE_SOURCES:
        raise BadgeGrantError("invalid_source")
    if not isinstance(public_reason, str) or not 12 <= len(public_reason.strip()) <= 280:
        raise BadgeGrantError("invalid_public_reason")
    if not isinstance(evidence_ref, str) or not 3 <= len(evidence_ref) <= 100:
        raise BadgeGrantError("invalid_evidence_ref")
    if public_url is not None and _public_evidence_url(public_url) is None:
        raise BadgeGrantError("invalid_public_url")
    if (not isinstance(awarded_on, date) or hasattr(awarded_on, "hour")
            or awarded_on > timezone.localdate(timezone=MELBOURNE)):
        raise BadgeGrantError("invalid_awarded_on")
    if source in ("auto", "backfill") and (
        not isinstance(rule_id, str) or not rule_id or type(rule_version) is not int or rule_version < 1
    ):
        raise BadgeGrantError("rule_required")
    extra = dict(extra or {})
    if set(extra) - EXTRA_KEYS or not all(_short_scalar(value) for value in extra.values()):
        raise BadgeGrantError("invalid_extra")
    if extra.get("awarded_on_source", "source") not in AWARDED_ON_SOURCES:
        raise BadgeGrantError("invalid_extra")
    return extra


def _metadata(badge_id, *, source, awarded_on, evidence_ref, public_reason, public_url,
              rule_id, rule_version, recognition, proposal_key, extra):
    metadata = dict(
        badge_id=badge_id,
        public_reason=public_reason.strip(),
        public_url=public_url,
        evidence_ref=evidence_ref,
        awarded_on=awarded_on.isoformat(),
        awarded_on_source=extra.pop("awarded_on_source", "source"),
        source=source,
    )
    if rule_id is not None:
        metadata.update(rule_id=rule_id, rule_version=rule_version)
    if recognition is not None:
        metadata["recognition_id"] = str(recognition.pk)
    if proposal_key is not None:
        metadata["proposal_key"] = proposal_key
    metadata.update(extra)
    return metadata


def _lock_member(user):
    """Lock the member row; None when the account is gone or no longer active."""
    current = get_user_model().objects.select_for_update().filter(pk=user.pk).first()
    return current if current is not None and current.is_active else None


def _history_entry(row, action, *, actor=None, **fields):
    entry = dict(action=action, status=row.status, at=timezone.now().isoformat())
    if actor is not None:
        entry["actor_id"] = actor.pk
    entry.update({key: value for key, value in fields.items() if value is not None})
    return entry


def _reactivate_row(row, *, actor=None):
    metadata = dict(row.metadata)
    previous = {key: metadata.pop(key) for key in ("revoked_at", "revoked_reason", "revoked_by") if key in metadata}
    metadata["history"] = [*metadata.get("history", []), _history_entry(row, "reactivated", actor=actor, **previous)]
    row.status = keys.AWARDED
    row.metadata = metadata
    row.save(update_fields=["status", "metadata", "updated_at"])


def _can_reactivate(row):
    return (row.status == keys.REVOKED and keys.is_engine_row(row.metadata)
            and not row.metadata.get("manual_revoke"))


def _existing_result(row, key, *, actor):
    """Apply the existing-key rules: never rewrite metadata; reactivate engine rows."""
    if row.status == keys.AWARDED:
        return GrantResult("exists", key)
    if _can_reactivate(row):
        _reactivate_row(row, actor=actor)
        return GrantResult("reactivated", key)
    return GrantResult("exists", key, REVOKED_HOLD)


def _write(user, key, kind, metadata, *, recognition, actor):
    """Create or reconcile one row under the member lock. Returns a GrantResult."""
    scope = community_id()
    with transaction.atomic():
        if _lock_member(user) is None:
            return GrantResult("ineligible", key, INACTIVE)
        row = VolunteerSourceReceipt.objects.select_for_update().filter(community=scope, source_key=key).first()
        if row is not None:
            if row.actor_id != user.pk or row.origin != keys.ORIGIN or row.kind != kind:
                raise BadgeGrantError("key_conflict")
            return _existing_result(row, key, actor=actor)
        try:
            with transaction.atomic():
                VolunteerSourceReceipt.objects.create(
                    community=scope, source_key=key, origin=keys.ORIGIN, kind=kind, actor_id=user.pk,
                    status=keys.AWARDED, metadata=metadata, occurred_at=timezone.now(), recognition=recognition,
                )
        except IntegrityError:
            # Another writer created the key between our read and insert.
            return GrantResult("exists", key)
    return GrantResult("created", key)


def _precheck(user, badge_id, source):
    """Catalogue and eligibility checks shared by grants and tiers, before any lock."""
    entry = definition(badge_id)
    if entry is None:
        return None, UNKNOWN_BADGE
    if source in ("auto", "backfill") and entry["mode"] == "auto" and is_inactive(badge_id):
        return None, INACTIVE_RULE
    reason = ineligible_ids([user.pk], staff_ok=entry["staff_ok"]).get(user.pk)
    return entry, reason


def validate_grant(badge_id, *, tier=None, source, awarded_on, evidence_ref, public_reason, public_url=None,
                   rule_id=None, rule_version=None, extra=None):
    """The input and catalogue checks of a grant, with no query and no lock.

    For callers that already ran ``ineligible_ids`` for a whole page (the
    daily job's shadow mode), so a preview costs no query per row. Returns
    None when the grant would be accepted, else ``unknown_badge`` or
    ``inactive_rule``. Raises ``BadgeGrantError`` on invalid input, as
    ``grant_badge`` would.
    """
    _validate(badge_id, source=source, awarded_on=awarded_on, evidence_ref=evidence_ref,
              public_reason=public_reason, public_url=public_url, rule_id=rule_id,
              rule_version=rule_version, extra=extra)
    entry = definition(badge_id)
    if entry is None:
        return UNKNOWN_BADGE
    if source in ("auto", "backfill") and entry["mode"] == "auto" and is_inactive(badge_id):
        return INACTIVE_RULE
    if tier is not None and tier_level(badge_id, tier) is None:
        raise BadgeGrantError("unknown_tier")
    return None


def grant_badge(user, badge_id, *, source, awarded_on, evidence_ref, public_reason,
                public_url=None, rule_id=None, rule_version=None, recognition=None,
                proposal_key=None, actor=None, extra=None, dry_run=False) -> GrantResult:
    """Grant ``badge_id`` to ``user`` once. Call inside ``transaction.atomic()``.

    Returns ``created``, ``exists`` (``reason="revoked_hold"`` for a revoked row
    that may not come back), ``reactivated``, ``ineligible`` (with a reason
    code), ``unknown_badge`` or ``dry_run``. Raises ``BadgeGrantError`` on
    invalid input.
    """
    key = keys.grant_key(user.pk, badge_id)
    extra = _validate(badge_id, source=source, awarded_on=awarded_on, evidence_ref=evidence_ref,
                      public_reason=public_reason, public_url=public_url, rule_id=rule_id,
                      rule_version=rule_version, extra=extra)
    entry, reason = _precheck(user, badge_id, source)
    if entry is None:
        return GrantResult("unknown_badge", key, reason)
    if reason is not None:
        return GrantResult("ineligible", key, reason)
    if dry_run:
        return GrantResult("dry_run", key)
    metadata = _metadata(badge_id, source=source, awarded_on=awarded_on, evidence_ref=evidence_ref,
                         public_reason=public_reason, public_url=public_url, rule_id=rule_id,
                         rule_version=rule_version, recognition=recognition, proposal_key=proposal_key,
                         extra=extra)
    return _write(user, key, keys.GRANT_KIND, metadata, recognition=recognition, actor=actor)


def grant_tier(user, badge_id, tier, *, source, awarded_on, evidence_ref, public_reason,
               public_url=None, rule_id=None, rule_version=None, recognition=None,
               proposal_key=None, actor=None, extra=None, dry_run=False) -> GrantResult:
    """Grant one tier (``tier`` is the threshold value) and make sure the base grant exists.

    A base grant held back (``revoked_hold``) holds the tier back too.
    """
    if definition(badge_id) is None:
        return GrantResult("unknown_badge", keys.grant_key(user.pk, badge_id), UNKNOWN_BADGE)
    level = tier_level(badge_id, tier)
    if level is None:
        raise BadgeGrantError("unknown_tier")
    key = keys.tier_key(user.pk, badge_id, tier)
    kwargs = dict(source=source, awarded_on=awarded_on, evidence_ref=evidence_ref, public_reason=public_reason,
                  public_url=public_url, rule_id=rule_id, rule_version=rule_version, recognition=recognition,
                  proposal_key=proposal_key, actor=actor, extra=extra, dry_run=dry_run)
    with transaction.atomic():
        base = grant_badge(user, badge_id, **kwargs)
        if base.status in ("unknown_badge", "ineligible"):
            return GrantResult(base.status, key, base.reason)
        if base.status == "dry_run":
            return GrantResult("dry_run", key)
        if base.reason == REVOKED_HOLD:
            return GrantResult("exists", key, REVOKED_HOLD)
        tier_extra = _validate(badge_id, source=source, awarded_on=awarded_on, evidence_ref=evidence_ref,
                               public_reason=public_reason, public_url=public_url, rule_id=rule_id,
                               rule_version=rule_version, extra=extra)
        metadata = _metadata(badge_id, source=source, awarded_on=awarded_on, evidence_ref=evidence_ref,
                             public_reason=public_reason, public_url=public_url, rule_id=rule_id,
                             rule_version=rule_version, recognition=recognition, proposal_key=proposal_key,
                             extra=tier_extra)
        metadata.update(tier=level, threshold=tier)
        result = _write(user, key, keys.TIER_KIND, metadata, recognition=recognition, actor=actor)
        return replace(result, base_status=base.status)


def _revoke_row(row, *, reason_code, actor, manual, extra_history=None):
    metadata = dict(row.metadata)
    metadata["history"] = [*metadata.get("history", []),
                           _history_entry(row, "revoked", actor=actor, reason=reason_code, **(extra_history or {}))]
    metadata.update(revoked_at=timezone.now().isoformat(), revoked_reason=reason_code,
                    revoked_by=actor.pk if actor is not None else None)
    if manual:
        metadata["manual_revoke"] = True
    row.status = keys.REVOKED
    row.metadata = metadata
    row.save(update_fields=["status", "metadata", "updated_at"])


def _source_allowed(row, only_sources):
    return only_sources is None or (isinstance(row.metadata, dict) and row.metadata.get("source") in only_sources)


def _check_reason(reason_code):
    if not isinstance(reason_code, str) or not keys.REASON_CODE.match(reason_code):
        raise BadgeGrantError("invalid_reason_code")


def revoke_badge(user, badge_id, *, reason_code, actor=None, only_sources=("auto", "approval", "backfill"),
                 recognition=None, manual=False) -> bool:
    """Revoke an awarded grant and its awarded tier rows. True when the grant changed.

    Only rows whose ``metadata.source`` is in ``only_sources`` are touched;
    ``None`` means any row (the manual revoke command). ``recognition`` limits
    the revoke to the grant linked to that approval. ``manual=True`` records
    ``manual_revoke``, which stops later reactivation.
    """
    _check_reason(reason_code)
    scope = community_id()
    with transaction.atomic():
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        row = VolunteerSourceReceipt.objects.select_for_update().filter(
            community=scope, source_key=keys.grant_key(user.pk, badge_id), origin=keys.ORIGIN,
            kind=keys.GRANT_KIND, actor_id=user.pk,
        ).first()
        if row is None or row.status != keys.AWARDED or not _source_allowed(row, only_sources):
            return False
        if recognition is not None and row.recognition_id != recognition.pk:
            return False
        _revoke_row(row, reason_code=reason_code, actor=actor, manual=manual)
        for tier_row in VolunteerSourceReceipt.objects.select_for_update().filter(
            community=scope, origin=keys.ORIGIN, kind=keys.TIER_KIND, actor_id=user.pk, status=keys.AWARDED,
            source_key__startswith=keys.tier_prefix(user.pk, badge_id),
        ).order_by("source_key"):
            if _source_allowed(tier_row, only_sources):
                _revoke_row(tier_row, reason_code=reason_code, actor=actor, manual=manual)
    return True


def revoke_tier(user, badge_id, tier, *, reason_code, actor=None, only_sources=("auto", "approval", "backfill"),
                manual=False) -> bool:
    """Revoke one awarded tier row (``tier`` is the threshold value). True when it changed."""
    _check_reason(reason_code)
    scope = community_id()
    with transaction.atomic():
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        row = VolunteerSourceReceipt.objects.select_for_update().filter(
            community=scope, source_key=keys.tier_key(user.pk, badge_id, tier), origin=keys.ORIGIN,
            kind=keys.TIER_KIND, actor_id=user.pk,
        ).first()
        if row is None or row.status != keys.AWARDED or not _source_allowed(row, only_sources):
            return False
        _revoke_row(row, reason_code=reason_code, actor=actor, manual=manual)
    return True


def reactivate(user, badge_id, *, tier=None, actor=None) -> bool:
    """Bring back a revoked engine row that was not manually revoked. True when it changed.

    Rows from the reviewed import and manual revokes never come back.
    """
    key = keys.tier_key(user.pk, badge_id, tier) if tier is not None else keys.grant_key(user.pk, badge_id)
    kind = keys.TIER_KIND if tier is not None else keys.GRANT_KIND
    with transaction.atomic():
        if _lock_member(user) is None:
            return False
        row = VolunteerSourceReceipt.objects.select_for_update().filter(
            community=community_id(), source_key=key, origin=keys.ORIGIN, kind=kind, actor_id=user.pk,
        ).first()
        if row is None or not _can_reactivate(row):
            return False
        _reactivate_row(row, actor=actor)
    return True
