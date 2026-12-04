"""Reviewed badge backfill: a dry-run plan, its review summary, and the apply (02 §5.1, §5.2).

The backfill shares the rule functions with the daily job. It is run by hand
(``manage.py backfill_volunteer_badges``), never by the scheduler.

- ``build_plan`` (dry run) loops each rule's ``scan`` from the start (or
  ``since``) to a fixed past ``until``, dedupes hits on (member, badge, tier),
  leaves out pairs and tiers already held (any status) and ineligible members
  (counted by reason), and puts ``propose=True`` hits in a separate
  ``proposals`` list. It also lists undated grants that a rule can date
  (``dating``). It writes nothing and takes no lock, so it runs inside
  ``SET TRANSACTION READ ONLY``.
- ``canonical_bytes`` makes the plan's bytes stable for the same data, so its
  sha256 is what the owner approves.
- ``apply_plan`` re-checks the sha, the community and every rule version, then
  writes through ``grant_badge``/``grant_tier``/``propose_badge`` with
  ``source="backfill"``, in batches, each in its own transaction. Every key is
  idempotent, so a re-run after a crash continues safely. It ends by setting
  each daily rule's ``BadgeRuleState.live_from`` to the plan's ``until``.
- ``apply_dating`` sets only ``awarded_on`` (and its audit keys) on undated grants.
"""

import csv
import hashlib
import io
import json
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.utils import timezone

from ..access import community_id
from ..models import BadgeDigestRun, BadgeRuleState, VolunteerRecognition, VolunteerSourceReceipt
from . import keys
from .catalogue import definition
from .eligibility import ineligible_ids
from .grants import grant_badge, grant_tier, validate_grant
from .proposals import propose_badge
from .rules import REGISTRY
from .rules.base import MELBOURNE, local_date

SHADOW_DAYS = 14
CHUNK = 500
PLAN_FIELDS = ("member_id", "badge_id", "tier", "awarded_on", "evidence_ref", "public_reason", "public_url",
               "rule_id", "rule_version")


class PlanError(ValueError):
    """The plan or its inputs were refused. ``code`` is safe to print."""

    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}{': ' + detail if detail else ''}")


@contextmanager
def read_only():
    """A transaction that refuses writes on PostgreSQL (``SET TRANSACTION READ ONLY``).

    SQLite has no such statement; there the callers' no-write tests stand in.
    The transaction is always rolled back, so nothing can leak out either way.
    """
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
        yield
        transaction.set_rollback(True)


def resolve_rules(spec):
    """Rules named by ``all`` or a comma-separated list of ids, in registry order."""
    if spec == "all":
        return list(REGISTRY.values())
    wanted = [part.strip() for part in str(spec or "").split(",") if part.strip()]
    unknown = sorted(set(wanted) - set(REGISTRY))
    if not wanted or unknown:
        raise PlanError("unknown_rules", ",".join(unknown))
    return [rule for rule_id, rule in REGISTRY.items() if rule_id in wanted]


def shadow_status(rules, *, now):
    """Aggregate completed Melbourne shadow dates from current-version retained evidence."""
    rules = list(rules)
    versions = {rule.id: rule.version for rule in rules if not rule.backfill_only}
    counts = Counter()
    if versions:
        days = BadgeDigestRun.objects.filter(community=community_id(), local_date__lte=local_date(now)).order_by(
            "-local_date").values_list("payload__shadow_completed", flat=True)
        for completed in days.iterator(chunk_size=30):
            if not isinstance(completed, dict):
                continue
            for rule_id, version in versions.items():
                value = completed.get(rule_id)
                if type(value) is int and value == version:
                    counts[rule_id] += 1
    result = []
    for rule in rules:
        required = 0 if rule.backfill_only else SHADOW_DAYS
        source_check = getattr(rule, "shadow_source_status", None)
        if source_check:
            from .state import start_of_local_day
            source_status = source_check(start_of_local_day(now))
        else:
            source_status = "backfill_only" if rule.backfill_only else "backend"
        result.append(dict(rule_id=rule.id, version=rule.version, observed=counts[rule.id], required=required,
                           shortfall=max(0, required - counts[rule.id]), backfill_only=rule.backfill_only,
                           source_status=source_status))
    return result


def short_shadow(rules, *, now, allow=()):
    """Rules without fourteen completed local shadow dates at the reviewed version.

    Each digest contributes one per-rule marker after its final successful
    page. Historical unversioned digests and elapsed age cannot prove a pass.
    """
    allowed = set(allow)
    return sorted(row["rule_id"] for row in shadow_status(rules, now=now)
                  if row["shortfall"] and row["rule_id"] not in allowed)


def _key(member_id, badge_id, tier):
    return keys.grant_key(member_id, badge_id) if tier is None else keys.tier_key(member_id, badge_id, tier)


def _chunks(values, size=CHUNK):
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _existing(source_keys):
    """``{source_key: (status, awarded_on)}`` for existing grant and tier rows, in bounded chunks."""
    found = {}
    for chunk in _chunks(sorted(source_keys)):
        for key, status, awarded_on in VolunteerSourceReceipt.objects.filter(
            community=community_id(), source_key__in=chunk,
        ).values_list("source_key", "status", "metadata__awarded_on"):
            found[key] = (status, awarded_on)
    return found


def _open_proposals(pairs):
    """``(member_id, badge_id)`` pairs with an open proposal, in bounded chunks."""
    members = sorted({member_id for member_id, _ in pairs})
    found = set()
    for chunk in _chunks(members):
        for actor_id, badge_id in VolunteerSourceReceipt.objects.filter(
            community=community_id(), origin=keys.ORIGIN, kind=keys.PROPOSAL_KIND, status=keys.PROPOSED,
            actor_id__in=chunk,
        ).values_list("actor_id", "metadata__badge_id"):
            found.add((actor_id, badge_id))
    return found & set(pairs)


def _ineligible(hits):
    """``{(member_id, staff_ok): reason}``, one bulk check per ``staff_ok`` value and chunk."""
    groups = {}
    for hit in hits:
        entry = definition(hit.badge_id) or {}
        groups.setdefault(bool(entry.get("staff_ok")), set()).add(hit.user_id)
    result = {}
    for staff_ok, members in groups.items():
        for chunk in _chunks(sorted(members)):
            for member_id, reason in ineligible_ids(chunk, staff_ok=staff_ok).items():
                result[(member_id, staff_ok)] = reason
    return result


def scan_rule(rule, *, until, since=None):
    """Yield historical hits page by page, including separately sourced history."""
    after = (since, None) if since is not None else None
    while True:
        page, cursor, more = rule.scan(after=after, until=until, limit=rule.row_cap)
        yield from page
        if not more or cursor is None:
            break
        if cursor == after:
            raise PlanError("historical_cursor_stalled", rule.id)
        after = cursor
    yield from (hit for hit in rule.history_hits(until=until, since=since)
                if since is None or hit.became_true_at >= since)


def _row(rule, hit):
    row = dict(member_id=hit.user_id, badge_id=hit.badge_id, tier=hit.tier,
               awarded_on=local_date(hit.became_true_at).isoformat(), evidence_ref=hit.evidence_ref,
               public_reason=hit.public_reason, public_url=hit.public_url, rule_id=rule.id,
               rule_version=rule.version)
    if hit.recognition_id is not None:
        row["recognition_id"] = str(hit.recognition_id)
    return row


def _sort_key(row):
    return (row["member_id"], row["badge_id"], -1 if row["tier"] is None else row["tier"])


def build_plan(rules, *, until, since=None):
    """``(plan, dating, summary)`` for a dry run. Reads only; call inside ``read_only()``.

    ``plan`` is the reviewed file's content, ``dating`` the undated grants a
    rule can date, and ``summary`` counts for stdout (no per-person lines).
    """
    unique = {}
    for rule in rules:
        for hit in scan_rule(rule, until=until, since=since):
            identity = (hit.user_id, hit.badge_id, hit.tier, hit.propose)
            previous = unique.get(identity)
            if previous is None or ((hit.noticed, hit.became_true_at, hit.evidence_ref)
                                    < (previous[1].noticed, previous[1].became_true_at, previous[1].evidence_ref)):
                unique[identity] = (rule, hit)
    hits = unique.values()
    existing = _existing({_key(hit.user_id, hit.badge_id, hit.tier) for _, hit in hits})
    bad = _ineligible([hit for _, hit in hits])
    grant_pairs = {(hit.user_id, hit.badge_id) for _, hit in hits if not hit.propose and hit.tier is None}
    open_pairs = _open_proposals({(hit.user_id, hit.badge_id) for _, hit in hits if hit.propose})
    excluded, problems = Counter(), Counter()
    rows, proposals, dating = [], [], {}
    planned = set()
    for rule, hit in hits:
        if hit.noticed:
            excluded["historical_date_unknown"] += 1
            continue
        key = _key(hit.user_id, hit.badge_id, hit.tier)
        held = existing.get(key)
        row = _row(rule, hit)
        if held is not None:
            excluded["held"] += 1
            status, awarded_on = held
            if (hit.tier is None and status == keys.AWARDED and not awarded_on and not hit.propose
                    and key not in dating):
                dating[key] = dict(source_key=key, awarded_on=row["awarded_on"], awarded_on_source="source",
                                   evidence_ref=hit.evidence_ref)
            continue
        entry = definition(hit.badge_id) or {}
        reason = bad.get((hit.user_id, bool(entry.get("staff_ok"))))
        if reason is not None:
            excluded[reason] += 1
            continue
        if hit.propose:
            if (hit.user_id, hit.badge_id) in grant_pairs or (hit.user_id, hit.badge_id) in open_pairs:
                excluded["held"] += 1
                continue
            if (hit.user_id, hit.badge_id) in planned:
                continue
            planned.add((hit.user_id, hit.badge_id))
            proposals.append(row)
            continue
        problem = validate_grant(hit.badge_id, tier=hit.tier, source="backfill",
                                 awarded_on=date.fromisoformat(row["awarded_on"]), evidence_ref=hit.evidence_ref,
                                 public_reason=hit.public_reason, public_url=hit.public_url, rule_id=rule.id,
                                 rule_version=rule.version)
        if problem is not None:
            problems[problem] += 1
            continue
        rows.append(row)
    plan = dict(
        community=community_id(), until=until.isoformat(), since=since.isoformat() if since else None,
        rule_versions={rule.id: rule.version for rule in rules},
        rows=sorted(rows, key=_sort_key), proposals=sorted(proposals, key=_sort_key),
        excluded=dict(sorted(excluded.items())),
    )
    dating_plan = dict(community=plan["community"], rows=sorted(dating.values(), key=lambda row: row["source_key"]))
    return plan, dating_plan, summarise(plan, problems=problems)


def canonical_bytes(plan):
    """The plan's stable bytes: sorted keys, no spaces, UTF-8, no timestamp inside."""
    return json.dumps(plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def summarise(plan, *, problems=None):
    """Counts only: rows by badge and rule, new holders, proposals and exclusions by reason."""
    by_badge = Counter(row["badge_id"] for row in plan["rows"])
    by_rule = Counter(row["rule_id"] for row in plan["rows"])
    proposals = Counter(row["badge_id"] for row in plan["proposals"])
    summary = dict(
        rows=len(plan["rows"]), proposals=len(plan["proposals"]),
        new_holders=len({row["member_id"] for row in plan["rows"]}),
        by_badge=dict(sorted(by_badge.items())), by_rule=dict(sorted(by_rule.items())),
        proposals_by_badge=dict(sorted(proposals.items())), excluded=dict(plan.get("excluded") or {}),
    )
    if problems:
        summary["refused_by_validation"] = dict(sorted(problems.items()))
    return summary


def evidence_csv(plan):
    """The private evidence CSV (one row per grant or proposal). Stays beside the plan, never in the session."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["kind", "member_id", "badge_id", "tier", "awarded_on", "evidence_ref", "rule_id", "rule_version"])
    for kind, rows in (("grant", plan["rows"]), ("proposal", plan["proposals"])):
        for row in rows:
            writer.writerow([kind, row["member_id"], row["badge_id"], "" if row["tier"] is None else row["tier"],
                             row["awarded_on"], row["evidence_ref"], row["rule_id"], row["rule_version"]])
    return out.getvalue()


def load_plan(data, *, sha256):
    """Parse plan bytes after checking their sha256, the community and the rule versions."""
    if not isinstance(sha256, str) or sha256_hex(data) != sha256.strip().lower():
        raise PlanError("sha256_mismatch")
    try:
        plan = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PlanError("invalid_plan") from None
    if not isinstance(plan, dict) or not isinstance(plan.get("rows"), list) or not isinstance(
            plan.get("proposals"), list) or not isinstance(plan.get("rule_versions"), dict):
        raise PlanError("invalid_plan")
    if plan.get("community") != community_id():
        raise PlanError("community_mismatch")
    changed = sorted(rule_id for rule_id, version in plan["rule_versions"].items()
                     if rule_id not in REGISTRY or REGISTRY[rule_id].version != version)
    if changed:
        raise PlanError("rule_version_changed", ",".join(changed))
    for rows in (plan["rows"], plan["proposals"]):
        if any(not isinstance(row, dict) or row.get("rule_id") not in plan["rule_versions"]
               or row.get("rule_version") != plan["rule_versions"][row["rule_id"]] for row in rows):
            raise PlanError("invalid_plan")
    try:
        datetime.fromisoformat(plan["until"])
    except (KeyError, TypeError, ValueError):
        raise PlanError("invalid_plan") from None
    return plan


def previously_applied_rules(plan, sha):
    """Rules demonstrably covered by this exact previous reviewed apply.

    This preserves resumable SHA replays when old daily reports have expired.
    A zero-row rule can only be replaying its exact original version/cutover.
    """
    from django.db.models.fields.json import KeyTextTransform
    touched = set(VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, metadata__evidence_sha256=sha,
    ).annotate(applied_rule=KeyTextTransform("rule_id", "metadata"))
      .values_list("applied_rule", flat=True).order_by().distinct())
    with_rows = {row["rule_id"] for group in (plan["rows"], plan["proposals"]) for row in group}
    no_rows = set(plan["rule_versions"]) - with_rows
    versions = BadgeRuleState.objects.filter(community=community_id(), rule_id__in=no_rows,
        live_from=datetime.fromisoformat(plan["until"])).values_list("rule_id", "rule_version")
    return touched | {rule_id for rule_id, version in versions if version == plan["rule_versions"][rule_id]}


def check_reviewer(reviewer_id):
    """The reviewer must be an active account with ``can_publish`` (as the reviewed import)."""
    from ..access import VolunteerError, require_capability

    reviewer = get_user_model().objects.filter(pk=reviewer_id, is_active=True).first()
    if reviewer is None:
        raise PlanError("reviewer_unavailable")
    try:
        require_capability(reviewer, "can_publish")
    except VolunteerError:
        raise PlanError("reviewer_not_allowed") from None
    return reviewer


def _write_row(row, *, user, recognition, sha, reviewer, propose):
    extra = {"evidence_sha256": sha, "reviewer_id": reviewer.pk}
    awarded_on = date.fromisoformat(row["awarded_on"])
    if propose:
        result = propose_badge(user, row["badge_id"], rule_id=row["rule_id"], evidence_ref=row["evidence_ref"],
                               public_reason=row["public_reason"], awarded_on=awarded_on, extra=extra,
                               recognition=recognition)
        return ("proposed" if result.status == "created" else result.status), None
    kwargs = dict(source="backfill", awarded_on=awarded_on, evidence_ref=row["evidence_ref"],
                  public_reason=row["public_reason"], public_url=row.get("public_url"), rule_id=row["rule_id"],
                  rule_version=row["rule_version"], recognition=recognition, extra=extra)
    if row.get("tier") is not None:
        result = grant_tier(user, row["badge_id"], row["tier"], **kwargs)
        return result.status, result.base_status
    return grant_badge(user, row["badge_id"], **kwargs).status, None


def _stale_awards(batch):
    """Evaluate reversible entitlement again after the review window."""
    holders_by_rule, reviewed = {}, {}
    for row, propose in batch:
        entry = definition(row["badge_id"])
        rule = REGISTRY[row["rule_id"]]
        if not propose and hasattr(rule, "stale_qualifications"):
            reviewed.setdefault(rule.id, []).append((row["member_id"], row["badge_id"], row.get("tier"),
                                                    row["evidence_ref"], date.fromisoformat(row["awarded_on"])))
        elif not propose and entry and entry["reversible"] and row.get("recognition_id") is None:
            holders_by_rule.setdefault(row["rule_id"], []).append(
                (row["member_id"], row["badge_id"], row.get("tier")),
            )
    stale = {(rule_id, *identity) for rule_id, items in reviewed.items()
             for identity in REGISTRY[rule_id].stale_qualifications(items)}
    return stale | {(rule_id, reversal.user_id, reversal.badge_id, reversal.tier)
            for rule_id, holders in holders_by_rule.items()
            for reversal in REGISTRY[rule_id].reversals(holders=holders)}


def _approval_still_matches(row, recognition, propose):
    from .approval_links import APPROVAL_LINKS, _human_approval, badge_for

    return (
        recognition.user_id == row["member_id"]
        and APPROVAL_LINKS.get(recognition.action_key) == row["badge_id"]
        and _human_approval(recognition) is not None
        and (badge_for(recognition) is None) == propose
        and local_date(recognition.occurred_at).isoformat() == row["awarded_on"]
        and row["evidence_ref"] == f"volunteer.recognition:{recognition.pk}"
    )


def apply_plan(data, *, sha256, reviewer_id, batch_size=200, now=None):
    """Write a reviewed plan. Returns counts: created, exists, proposed, ineligible_now and others.

    Each batch is its own transaction. A member deactivated (or banned, and so
    on) since the dry run is counted as ``ineligible_now``, never raised. A
    linked recognition reversed since the dry run is counted as
    ``recognition_reversed`` and not granted.
    """
    plan = load_plan(data, sha256=sha256)
    reviewer = check_reviewer(reviewer_id)
    if type(batch_size) is not int or batch_size < 1:
        raise PlanError("invalid_batch_size")
    sha = sha256.strip().lower()
    counts, base_counts, tier_counts = Counter(), Counter(), Counter()
    entries = [(row, False) for row in plan["rows"]] + [(row, True) for row in plan["proposals"]]
    user_model = get_user_model()
    for start in range(0, len(entries), batch_size):
        batch = entries[start:start + batch_size]
        wanted = {row["recognition_id"] for row, _ in batch if row.get("recognition_id") is not None}
        with transaction.atomic():
            if wanted:
                # Approval and account operations acquire the member lock before recognition.
                list(user_model.objects.select_for_update().filter(
                    pk__in={row["member_id"] for row, _ in batch},
                ).order_by("pk").values_list("pk", flat=True))
            recognitions = {str(record.pk): record for record in VolunteerRecognition.objects.select_for_update()
                            .filter(community=community_id(), pk__in=sorted(wanted), status="approved")
                            .only("pk", "user_id", "action_key", "occurred_at", "review_history").order_by("pk")} if wanted else {}
            stale = _stale_awards(batch)
            for row, propose in batch:
                recognition = None
                if row.get("recognition_id") is not None:
                    recognition = recognitions.get(row["recognition_id"])
                    if recognition is None:
                        counts["recognition_reversed"] += 1
                        continue
                    if row["rule_id"] == "approval_history" and not _approval_still_matches(row, recognition, propose):
                        counts["evidence_changed"] += 1
                        continue
                if (row["rule_id"], row["member_id"], row["badge_id"], row.get("tier")) in stale:
                    counts["evidence_changed"] += 1
                    continue
                status, base_status = _write_row(
                    row, user=user_model(pk=row["member_id"]), recognition=recognition, sha=sha,
                    reviewer=reviewer, propose=propose,
                )
                if not propose and status in ("created", "reactivated"):
                    (base_counts if row.get("tier") is None else tier_counts)[status] += 1
                if base_status in ("created", "reactivated"):
                    base_counts[base_status] += 1
                if status in ("created", "reactivated"):
                    status = "created"
                elif status == "ineligible":
                    status = "ineligible_now"
                counts[status] += 1
    live = mark_live(plan, now=now)
    return dict(sorted({"created": 0, "exists": 0, "proposed": 0, "ineligible_now": 0, **counts}.items()),
                base_awards=dict(base_counts), tier_awards=dict(tier_counts), live_from_set=live)


def mark_live(plan, *, now=None):
    """Set an initial live cutover on each reviewed daily rule. Returns newly armed ids."""
    from .state import state_for

    now = now or timezone.now()
    until = datetime.fromisoformat(plan["until"])
    done = []
    for rule_id in sorted(plan["rule_versions"]):
        rule = REGISTRY[rule_id]
        if rule.backfill_only:
            continue
        state = state_for(rule, now)
        if BadgeRuleState.objects.filter(pk=state.pk, live_from__isnull=True).update(live_from=until, updated_at=now):
            done.append(rule_id)
    return done


def load_dating(data, *, sha256):
    if not isinstance(sha256, str) or sha256_hex(data) != sha256.strip().lower():
        raise PlanError("sha256_mismatch")
    try:
        plan = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PlanError("invalid_plan") from None
    if not isinstance(plan, dict) or not isinstance(plan.get("rows"), list):
        raise PlanError("invalid_plan")
    if plan.get("community") != community_id():
        raise PlanError("community_mismatch")
    return plan


def _approval_dating_sources(rows, *, lock=False):
    """Read approval evidence in batches. Acquire recognition locks before badge locks."""
    from .approval_links import APPROVAL_LINKS

    ids = set()
    for row in rows:
        badge = row["source_key"].rsplit(":", 1)[-1]
        if badge not in APPROVAL_LINKS.values():
            continue
        ref = row.get("evidence_ref")
        if isinstance(ref, str) and ref.startswith("volunteer.recognition:"):
            try:
                ids.add(UUID(ref.split(":", 1)[1]))
            except ValueError:
                continue
    query = VolunteerRecognition.objects.filter(community=community_id(), status="approved")
    if lock:
        query = query.select_for_update()
    return {f"volunteer.recognition:{record.pk}": record for chunk in _chunks(sorted(ids))
            for record in query.filter(pk__in=chunk).only("pk", "user_id", "action_key", "occurred_at",
                                                         "review_history").order_by("pk")}


def _dating_problem(row, receipt, approvals):
    """Why a dating row cannot be applied to ``receipt``, or None."""
    if receipt is None or receipt.kind != keys.GRANT_KIND or receipt.origin != keys.ORIGIN:
        return "missing"
    if receipt.status != keys.AWARDED:
        return "not_awarded"
    if receipt.metadata.get("awarded_on"):
        return "already_dated"
    try:
        awarded_on = date.fromisoformat(row["awarded_on"])
    except (KeyError, TypeError, ValueError):
        return "invalid_date"
    if awarded_on > timezone.localtime(receipt.occurred_at, MELBOURNE).date():
        return "after_grant"
    from .approval_links import APPROVAL_LINKS

    badge = receipt.metadata.get("badge_id")
    if badge in APPROVAL_LINKS.values():
        ref = row.get("evidence_ref")
        recognition = approvals.get(ref) if isinstance(ref, str) else None
        if recognition is None or not _approval_still_matches(
            dict(row, badge_id=badge, member_id=receipt.actor_id), recognition, False,
        ):
            return "evidence_changed"
    return None


def preview_dating(plan):
    """Counts of dating rows that would apply, and of those refused by reason."""
    counts = Counter()
    rows = [row for row in plan["rows"] if isinstance(row, dict) and isinstance(row.get("source_key"), str)]
    if len(plan["rows"]) != len(rows):
        counts["invalid"] += len(plan["rows"]) - len(rows)
    approvals = _approval_dating_sources(rows)
    receipts = {}
    for chunk in _chunks([row["source_key"] for row in rows]):
        for receipt in VolunteerSourceReceipt.objects.filter(community=community_id(), source_key__in=chunk).only(
            "pk", "source_key", "kind", "origin", "status", "metadata", "occurred_at", "actor_id",
        ):
            receipts[receipt.source_key] = receipt
    for row in rows:
        counts[_dating_problem(row, receipts.get(row["source_key"]), approvals) or "would_date"] += 1
    return dict(sorted(counts.items()))


def apply_dating(data, *, sha256, reviewer_id, batch_size=200):
    """Date undated grants from a reviewed dating file. Sets only the dating keys. Returns counts."""
    plan = load_dating(data, sha256=sha256)
    reviewer = check_reviewer(reviewer_id)
    sha = sha256.strip().lower()
    counts = Counter()
    rows = [row for row in plan["rows"] if isinstance(row, dict) and isinstance(row.get("source_key"), str)]
    if len(plan["rows"]) != len(rows):
        counts["invalid"] += len(plan["rows"]) - len(rows)
    for start in range(0, len(rows), batch_size):
        batch = rows[start:start + batch_size]
        with transaction.atomic():
            approvals = _approval_dating_sources(batch, lock=True)
            for row in batch:
                receipt = VolunteerSourceReceipt.objects.select_for_update().filter(
                    community=community_id(), source_key=row["source_key"],
                ).first()
                problem = _dating_problem(row, receipt, approvals)
                if problem is not None:
                    counts[problem] += 1
                    continue
                metadata = dict(receipt.metadata)
                metadata.update(awarded_on=row["awarded_on"],
                                awarded_on_source=row.get("awarded_on_source") or "source",
                                dated_by=reviewer.pk, dated_with_sha256=sha)
                receipt.metadata = metadata
                receipt.save(update_fields=["metadata", "updated_at"])
                counts["dated"] += 1
    return dict(sorted({"dated": 0, **counts}.items()))


BATCH_WITHDRAWN = "backfill_batch_withdrawn"


def batch_rows(sha):
    """Awarded grant and tier rows, and open proposals, written by the backfill with plan ``sha``."""
    base = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, metadata__evidence_sha256=sha,
    )
    awarded = base.filter(kind__in=(keys.GRANT_KIND, keys.TIER_KIND), status=keys.AWARDED,
                          metadata__source="backfill")
    proposals = base.filter(kind=keys.PROPOSAL_KIND, status=keys.PROPOSED)
    return awarded, proposals


def revoke_batch(sha, *, actor, apply=False):
    """Preview (default) or withdraw one backfill batch. Returns counts by kind and badge.

    Only rows with ``metadata.source="backfill"`` and this plan sha are
    touched: grants and tiers are revoked with ``backfill_batch_withdrawn``
    (no ``manual_revoke``, so a corrected backfill or a live rule can bring
    them back), and the batch's open proposals are skipped. The sha goes in
    each row's history.
    """
    from .grants import _revoke_row

    awarded, proposals = batch_rows(sha)
    counts = dict(
        grants=Counter(awarded.filter(kind=keys.GRANT_KIND).values_list("metadata__badge_id", flat=True)),
        tiers=Counter(awarded.filter(kind=keys.TIER_KIND).values_list("metadata__badge_id", flat=True)),
        proposals=Counter(proposals.values_list("metadata__badge_id", flat=True)),
    )
    changed = Counter()
    if apply:
        members = sorted(set(awarded.values_list("actor_id", flat=True)) | set(proposals.values_list("actor_id", flat=True)))
        for member_id in members:
            with transaction.atomic():
                get_user_model().objects.select_for_update().filter(pk=member_id).first()
                for row in awarded.filter(actor_id=member_id).select_for_update().order_by("kind", "source_key"):
                    _revoke_row(row, reason_code=BATCH_WITHDRAWN, actor=actor, manual=False,
                                extra_history={"evidence_sha256": sha})
                    changed["revoked"] += 1
                for row in proposals.filter(actor_id=member_id).select_for_update().order_by("source_key"):
                    metadata = dict(row.metadata)
                    metadata["history"] = [*metadata.get("history", []), dict(
                        decision="skip", reason=BATCH_WITHDRAWN, actor_id=actor.pk, evidence_sha256=sha,
                        at=timezone.now().isoformat(),
                    )]
                    row.status, row.metadata = keys.SKIPPED, metadata
                    row.save(update_fields=["status", "metadata", "updated_at"])
                    changed["skipped"] += 1
    return dict(
        grants=sum(counts["grants"].values()), tiers=sum(counts["tiers"].values()),
        proposals=sum(counts["proposals"].values()),
        by_badge={kind: dict(sorted(values.items())) for kind, values in counts.items()},
        applied=bool(apply), revoked=changed["revoked"], skipped=changed["skipped"],
    )


REVIEW_NOTIFICATION = "badge_backfill_review"


def review_text(plan, sha):
    """The owner's review DM: counts only, and the full sha256. No names, no emails."""
    summary = summarise(plan)
    lines = [
        "Badge backfill ready for review",
        f"Plan sha256: {sha}",
        f"New badges and tiers: {summary['rows']}, for {summary['new_holders']} members",
        f"Proposals for a second person: {summary['proposals']}",
    ]
    if summary["by_badge"]:
        lines.append("By badge: " + ", ".join(f"{badge} {n}" for badge, n in summary["by_badge"].items()))
    if summary["proposals_by_badge"]:
        lines.append("Proposals by badge: " + ", ".join(
            f"{badge} {n}" for badge, n in summary["proposals_by_badge"].items()))
    if summary["excluded"]:
        lines.append("Left out: " + ", ".join(f"{reason} {n}" for reason, n in summary["excluded"].items()))
    lines.append("To approve, reply in the thread naming this sha256.")
    return "\n".join(lines).replace("@", "")[:3000]


def review_key(user_id, sha):
    return f"staff-digest:badge-backfill:{user_id}:{sha[:64]}"


def notify_owner(data, *, client_factory=None, now=None):
    """DM the owner(s) the plan's review summary from Public Roo. Writes only delivery rows.

    Idempotent on the plan sha: a row that is not ``pending`` or ``retry`` is
    never sent again (an ambiguous send ends ``unknown``). Returns counts.
    """
    import uuid

    from roo.models import StaffDigestDelivery

    from .delivery import _roo_client
    from .recipients import digest_recipients, owner_ids

    sha = sha256_hex(data)
    plan = load_plan(data, sha256=sha)
    now = now or timezone.now()
    owners = [recipient for recipient in digest_recipients(sorted(owner_ids())) if recipient.is_owner]
    result = Counter()
    if not owners:
        return dict(status="no_reachable_owner", sha256=sha, sent=0)
    text = review_text(plan, sha)
    client = None
    for owner in owners:
        row, _ = StaffDigestDelivery.objects.get_or_create(
            idempotency_key=review_key(owner.user_id, sha),
            defaults=dict(recipient_id=owner.user_id, notification=REVIEW_NOTIFICATION,
                          local_date=timezone.localtime(now, MELBOURNE).date(), state="pending",
                          payload_sha256=sha),
        )
        if row.state not in ("pending", "retry"):
            result["already_" + row.state] += 1
            continue
        if not owner.slack_id:
            StaffDigestDelivery.objects.filter(pk=row.pk).update(state="skipped", reason="no_slack_identity")
            result["skipped"] += 1
            continue
        result[_send_review(row, owner.slack_id, text, client_factory or _roo_client, uuid=uuid,
                            client_holder=[client])] += 1
    return dict(status="completed", sha256=sha, **dict(sorted(result.items())))


def _send_review(row, slack_id, text, client_factory, *, uuid, client_holder):
    from roo.models import StaffDigestDelivery

    from integrations.services.slack_roo import public_roo_target

    def mark(state, **values):
        StaffDigestDelivery.objects.filter(pk=row.pk).update(state=state, updated_at=timezone.now(), **values)
        return state

    roo = public_roo_target()
    if roo is None:
        return mark("skipped", reason="public_roo_not_configured")
    try:
        client = client_holder[0] or client_factory()
        client_holder[0] = client
        identity = client.auth_test()
        if not identity.get("ok") or (identity.get("team_id"), identity.get("user_id")) != roo:
            return mark("retry", reason="public_roo_identity_mismatch")
        opened = client.conversations_open(users=[slack_id])
        channel = str((opened.get("channel") or {}).get("id") or "")
        if not opened.get("ok") or not channel.startswith("D"):
            return mark("retry", reason="dm_open_failed")
    except Exception:  # noqa: BLE001 - nothing was posted, so a later run may retry
        return mark("retry", reason="preflight_unavailable")
    with transaction.atomic():
        locked = StaffDigestDelivery.objects.select_for_update().filter(pk=row.pk, state__in=("pending", "retry"))
        if not locked.update(state="sending", channel_id=channel[:32], attempt_count=row.attempt_count + 1,
                             updated_at=timezone.now()):
            return "claim_replaced"
    try:
        response = client.chat_postMessage(
            channel=channel, text=text, unfurl_links=False, unfurl_media=False,
            client_msg_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{row.idempotency_key}:roo")),
        )
        if not response.get("ok") or not response.get("ts"):
            raise RuntimeError("Unconfirmed Slack delivery")
    except Exception:  # noqa: BLE001 - ambiguous: never sent again
        return mark("unknown", reason="slack_delivery_unconfirmed")
    return mark("sent", message_ts=str(response["ts"])[:32], reason="")
