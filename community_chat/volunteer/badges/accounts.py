"""Badge rows on account merge and account erasure (build spec 2.5).

Badge rows are grants, tiers and proposals (``origin=volunteer_badges``).
Profile publications and reviewed counts belong to the wider volunteer record,
which neither path handles yet, so they are left in place and the callers'
existing guards still refuse those accounts.
"""

from django.db.models import Q
from django.utils import timezone

from ..models import VolunteerSourceReceipt
from . import keys

BADGE_KINDS = (keys.GRANT_KIND, keys.TIER_KIND, keys.PROPOSAL_KIND)
MERGE_REASON = "account_merge"
# Account ids stored in other rows' metadata. They are ints, not foreign keys.
REFERENCE_KEYS = ("nominated_by", "approved_by", "revoked_by")


def badge_rows(user_ids):
    """Every grant, tier and proposal row of these accounts, in any community."""
    return VolunteerSourceReceipt.objects.filter(origin=keys.ORIGIN, kind__in=BADGE_KINDS, actor_id__in=user_ids)


def _metadata(row):
    return row.metadata if isinstance(row.metadata, dict) else {}


def _identity(row):
    """(badge, threshold) for a grant or tier row; threshold is None for grants."""
    metadata = _metadata(row)
    badge = metadata.get("badge_id")
    if not isinstance(badge, str):
        badge = row.source_key.split(":")[2] if row.source_key.count(":") >= 2 else None
    if row.kind == keys.TIER_KIND:
        threshold = metadata.get("threshold")
        if type(threshold) is not int:
            threshold = _key_number(row.source_key)
        return badge, threshold
    return badge, None


def _key_number(source_key):
    """The trailing number of a tier or proposal key, or None."""
    tail = source_key.rsplit(":", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _target_key(row, target_id):
    badge, threshold = _identity(row)
    if row.kind == keys.TIER_KIND:
        return keys.tier_key(target_id, badge, threshold)
    return keys.grant_key(target_id, badge)


def _rank(row, prefer):
    """Survivor order: awarded first, then the earliest ``awarded_on``, then ``prefer``."""
    awarded_on = _metadata(row).get("awarded_on")
    return (
        row.status != keys.AWARDED,
        awarded_on if isinstance(awarded_on, str) else "9999-99-99",
        row.pk != prefer,
    )


def _history(metadata, action, **fields):
    metadata["history"] = [*metadata.get("history", []), dict(action=action, at=timezone.now().isoformat(), **fields)]


def _lose(row, target_id):
    """Keep the losing duplicate as a revoked row under the target, out of every key family."""
    metadata = dict(_metadata(row))
    _history(metadata, "merged", status=row.status, account=row.actor_id, key=row.source_key)
    if row.status == keys.AWARDED:
        metadata["revoked_at"] = timezone.now().isoformat()
    metadata.update(revoked_reason=MERGE_REASON, revoked_by=None)
    row.metadata = metadata
    row.status = keys.REVOKED
    row.actor_id = target_id
    row.source_key = f"volunteer-badge-merged:{target_id}:{row.pk}"
    row.save(update_fields=["metadata", "status", "actor", "source_key", "updated_at"])


def _move(row, key, target_id):
    metadata = dict(_metadata(row))
    _history(metadata, "merged", status=row.status, account=row.actor_id, key=row.source_key)
    row.metadata = metadata
    row.actor_id = target_id
    row.source_key = key
    row.save(update_fields=["metadata", "status", "actor", "source_key", "updated_at"])


def merge_badge_rows(source, target):
    """Move the source's badge rows to the target inside the caller's transaction.

    Grants dedupe on badge and tiers on (badge, threshold): the survivor is the
    awarded row with the earliest ``awarded_on`` (the target's row on a tie)
    and takes the target's key; the loser is kept, revoked with reason
    ``account_merge``. Proposals are renumbered after the target's, and a
    moved proposal still open when the target holds the badge or already has
    an open one is closed as skipped. Metadata references to the source in
    other badge rows point at the target. Returns counts.
    """
    counts = dict(moved=0, deduplicated=0, proposals=0, references=0)
    rows = list(badge_rows((source.pk, target.pk)).select_for_update().order_by("community", "source_key", "pk"))
    by_scope = {}
    for row in rows:
        by_scope.setdefault(row.community, []).append(row)
    renamed = {}
    for scope_rows in by_scope.values():
        held = {}
        for row in scope_rows:
            if row.actor_id == target.pk and row.kind != keys.PROPOSAL_KIND:
                held[(row.kind, *_identity(row))] = row
        moving = [row for row in scope_rows if row.actor_id == source.pk and row.kind != keys.PROPOSAL_KIND]
        # Free the target's key first when a source row wins it.
        plans = []
        for row in moving:
            existing = held.get((row.kind, *_identity(row)))
            if existing is None:
                plans.append((row, None))
                continue
            winner = min((existing, row), key=lambda item: _rank(item, existing.pk))
            plans.append((row, existing) if winner is row else (None, row))
            counts["deduplicated"] += 1
        for winner, loser in plans:
            if winner is not None and loser is not None:
                _lose(loser, target.pk)
        for winner, loser in plans:
            if winner is None:
                _lose(loser, target.pk)
                continue
            old_key = winner.source_key
            _move(winner, _target_key(winner, target.pk), target.pk)
            renamed[old_key] = winner.source_key
            counts["moved"] += 1
        counts["proposals"] += _merge_proposals(scope_rows, source, target, renamed)
    counts["references"] = _repoint_references(source.pk, target.pk, renamed)
    return counts


def _merge_proposals(scope_rows, source, target, renamed):
    proposals = [row for row in scope_rows if row.kind == keys.PROPOSAL_KIND]
    source_rows = sorted(
        (row for row in proposals if row.actor_id == source.pk),
        key=lambda row: (_identity(row)[0], _key_number(row.source_key) or 0),
    )
    if not source_rows:
        return 0
    numbers, open_badges = {}, set()
    for row in proposals:
        if row.actor_id == target.pk:
            badge = _identity(row)[0]
            numbers[badge] = numbers.get(badge, 0) + 1
            if row.status == keys.PROPOSED:
                open_badges.add(badge)
    held = {
        _identity(row)[0] for row in badge_rows((target.pk,)).filter(
            community=scope_rows[0].community, kind=keys.GRANT_KIND, status=keys.AWARDED,
        )
    }
    moved = 0
    for row in source_rows:
        badge = _identity(row)[0]
        numbers[badge] = numbers.get(badge, 0) + 1
        old_key = row.source_key
        if row.status == keys.PROPOSED and (badge in held or badge in open_badges):
            metadata = dict(_metadata(row))
            metadata["skipped_reason"] = MERGE_REASON
            row.metadata = metadata
            row.status = keys.SKIPPED
        elif row.status == keys.PROPOSED:
            open_badges.add(badge)
        _move(row, keys.proposal_key(target.pk, badge, numbers[badge]), target.pk)
        renamed[old_key] = row.source_key
        moved += 1
    return moved


def _repoint_references(source_id, target_id, renamed):
    """Point ``nominated_by``/``approved_by``/``revoked_by`` and ``proposal_key`` at the target."""
    match = Q()
    for name in REFERENCE_KEYS:
        match |= Q(**{f"metadata__{name}": source_id})
    if renamed:
        match |= Q(metadata__proposal_key__in=list(renamed))
    changed = 0
    for row in VolunteerSourceReceipt.objects.select_for_update().filter(match, origin=keys.ORIGIN):
        metadata = dict(_metadata(row))
        for name in REFERENCE_KEYS:
            if metadata.get(name) == source_id:
                metadata[name] = target_id
        if metadata.get("proposal_key") in renamed:
            metadata["proposal_key"] = renamed[metadata["proposal_key"]]
        if metadata != row.metadata:
            row.metadata = metadata
            row.save(update_fields=["metadata", "updated_at"])
            changed += 1
    return changed


def unlink_badge_references(user_id):
    """Null ``nominated_by``, ``approved_by`` and ``revoked_by`` that name this account.

    Account erasure runs it before deleting the account's own badge rows.
    """
    match = Q()
    for name in REFERENCE_KEYS:
        match |= Q(**{f"metadata__{name}": user_id})
    changed = 0
    for row in VolunteerSourceReceipt.objects.select_for_update().filter(match, origin=keys.ORIGIN).exclude(
        actor_id=user_id, kind__in=BADGE_KINDS,
    ):
        metadata = dict(_metadata(row))
        for name in REFERENCE_KEYS:
            if metadata.get(name) == user_id:
                metadata[name] = None
        row.metadata = metadata
        row.save(update_fields=["metadata", "updated_at"])
        changed += 1
    return changed
