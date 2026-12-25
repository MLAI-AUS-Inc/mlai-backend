"""Another try for an article or a research that stopped, as the shared failure registry allows it.

Decisions are pure reads. Applying one first reserves its attempt under the
run's row lock; the request to Content Factory goes out after commit and keeps
the same run identity. Evidence-only writes deliberately leave the worker's
stall clock unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Literal
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from workflow_runs.models import ContentFactoryRun
from . import p2_foundation, registry_policy
from .run_state import ARTICLE_WORKFLOWS
from .saved_values import mapping, stamp

logger = logging.getLogger(__name__)
# Internal evidence from the exact keyed refusal, never a field from a provider payload.
_RUN_RESUME_REFUSED = object()
_RUN_RESUME_DECLINED = object()
# With one of these reasons Content Factory says that a run can't go on, however often it is asked. Any other refusal
# only means "not now", for example because the run is at work already.
FINAL_REFUSALS = frozenset({'research_content_shortfall_not_resumable', 'failure_requires_review',
                            'run_budget_exhausted', 'no_resumable_step'})
# What the registry's retry policies ask of Content Factory, and why.
RETRIES = {'retry_same_step': ('retry', 'backoff'), 'repair_owned_candidate': ('resume', 'repair')}
ACTIONS = frozenset(action for action, _reason in RETRIES.values())
# Content Factory can't go on with a research that failed. It answers 409 to the question, which reads like "still on
# its way" here, so a research was asked for again and again for a day. A founder starts a new one instead.
RESEARCHES = frozenset({'auto_discovery', 'island_refresh'})
# A founder ask is re-checked once a day while the founder has not acted, so a
# needs_user run never hogs the bounded sweep batch (B1).
AWAIT_OWNER_RECHECK = timedelta(hours=24)


def class_before_wall_enabled() -> bool:
    """``ARTICLES_SELF_HEAL_CLASS_BEFORE_WALL_ENABLED`` (B1, default on)."""
    return bool(getattr(settings, 'ARTICLES_SELF_HEAL_CLASS_BEFORE_WALL_ENABLED', True))


def preserve_code_enabled() -> bool:
    """``ARTICLES_SELF_HEAL_PRESERVE_CODE_ENABLED`` (B2, default on)."""
    return bool(getattr(settings, 'ARTICLES_SELF_HEAL_PRESERVE_CODE_ENABLED', True))


def run_failed_at(run):
    """When the run itself failed: its latest failed or blocked step's end, else its last update (B1).

    Self-heal's own writes never move ``updated_at``, so the wall is counted from
    the failure and not from the first sweep that noticed it.
    """
    ended = getattr(run, '_failed_step_at', _UNREAD)
    if ended is _UNREAD:
        ended = run_failed_step_at(run)
    return ended or getattr(run, 'updated_at', None)


def run_failed_step_at(run):
    """The end of the run's latest failed or blocked step, or None (one query)."""
    if getattr(run, 'pk', None) is None:
        return None
    return _failed_step_at().filter(run=run).values_list('completed_at', flat=True).first()


_UNREAD = object()


def _failed_step_at():
    """A run's failed or blocked steps that ended, latest first (the candidate query reads it in SQL)."""
    from workflow_runs.models import ContentFactoryRunStep, ContentFactoryStepStatus
    return (ContentFactoryRunStep.objects.filter(status__in=[ContentFactoryStepStatus.FAILED, ContentFactoryStepStatus.BLOCKED],
                                                 completed_at__isnull=False).order_by('-completed_at'))


def settled_without_delivery(run) -> bool:
    """D16: the run was closed and its points or its free article went back, so it never continues."""
    from founder_articles import unwritten
    return unwritten.closed(run)


@dataclass(frozen=True)
class Decision:
    """A closed recovery intent, including the earliest permitted execution time."""
    action: Literal['retry', 'resume', 'await_owner', 'observe', 'stop', 'none']
    at: datetime | None
    reason: str
    attempt: int
    cap: str | None
    mode: str


def policy_mode(organization):
    """Return policy only with both rollout gates on, for a startup P2 applies to."""
    return 'policy' if (getattr(settings, 'ARTICLES_SELF_HEAL_POLICY_ENABLED', False)
                        and p2_foundation.policy_v2_applies(organization)) else 'observe'


def _code(result):
    from .founder_journey_alerts import run_stop_code
    return run_stop_code(result)


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def _delivered(run):
    from .article_publication_evidence import delivered_content, useful_delivery
    return bool(mapping(run.result).get('draft_ready_v1')) or useful_delivery(run) or delivered_content(run)


def decide(run, *, now=None):
    """Choose one registry action without dispatching or changing any receipt."""
    now = now or timezone.now()
    result = mapping(run.result)
    mode = policy_mode(run.organization)
    receipt = mapping(result.get('self_heal_v1'))
    attempts = _count(receipt.get('attempts'))
    attempt = attempts + 1
    entry = registry_policy.effective_entry(_code(result), run.organization)
    limits = registry_policy.limits()
    first = min(stamp(receipt.get('first_failed_at')) or stamp(result.get('first_failed_at'))
                or run_failed_at(run) or now, now)
    started = min(stamp(receipt.get('last_action_at')) or first, now)
    research = run.workflow in RESEARCHES
    class_first = class_before_wall_enabled()

    def finish(action, at, reason, cap):
        if action in ACTIONS and research:
            # A research has no step to go on with.
            action, at, reason = 'stop', None, 'terminal'
        return Decision(action, at, reason if mode == 'policy' else 'legacy_observe', attempt, cap, mode)

    if _delivered(run):
        return Decision('none', None, 'delivered', attempt, None, mode)
    if run.status in {'cancelled', 'denied'}:
        return Decision('none', None, 'terminal', attempt, None, mode)
    if class_first and settled_without_delivery(run):
        # D16: points that went back end the run.
        return Decision('none', None, 'terminal', attempt, None, mode)
    pending = mapping(receipt.get('pending_action'))
    if pending.get('state') == 'refused':
        return finish('stop', None, 'refused', None)
    if pending.get('state') == 'reconciliation_required':
        return Decision('none', None, 'reconciliation_required', attempt, None, mode)
    if receipt.get('last_action') == 'stop':
        return Decision('none', None, 'terminal', attempt, None, mode)
    in_flight = pending.get('state') in {'reserved', 'uncertain'}
    classification = entry.get('failure_class') if entry else None
    if class_first and not in_flight:
        # Class before wall (B1): the wall only bounds work the engine retries or
        # repairs. A founder ask waits for the founder; a code no automatic path
        # can fix (unsupported) or that the registry does not know stops now.
        # An action still in flight is the engine's own work: it settles first.
        if classification == 'needs_user':
            return finish('await_owner', None, 'owner', None)
        if entry is None or classification == 'unsupported':
            return finish('stop', None, 'terminal', None)
    # An uncertain effect retains financial proof, but never extends the
    # recovery executor beyond the item wall indefinitely.
    if now - first >= timedelta(hours=limits['wall_hours']):
        return finish('stop', None, 'wall', 'wall')
    policy = entry.get('retry_policy') if entry else None
    if policy == 'retry_same_step' and now - first >= timedelta(hours=limits['max_elapsed_hours']):
        return finish('stop', None, 'cap', 'transient_elapsed')
    if in_flight and pending.get('action') in ACTIONS and not research:
        return Decision(pending['action'], stamp(pending.get('lease_until')), pending.get('reason') or 'backoff',
                        _count(pending.get('attempt')), None, mode)
    if policy == 'repair_owned_candidate' and attempts >= limits['repairable_max_attempts']:
        return finish('stop', None, 'cap', 'repairable_max_attempts')
    if policy in RETRIES:
        action, reason = RETRIES[policy]
        backoff = limits['backoff_minutes']
        return finish(action, started + timedelta(minutes=backoff[min(attempts, len(backoff) - 1)]), reason, None)
    if classification == 'needs_user':
        return finish('await_owner', None, 'owner', None)
    if classification == 'waiting':
        return finish('observe', None, 'waiting', None)
    # Another way to change a website is no way on for an article: it is written without one.
    return finish('stop', None, 'terminal', None)


def _write_locked_run(run, receipt):
    """Merge metadata into the fresh Run row the caller already holds locked."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('Policy metadata requires the current Run row lock')
    result = {**mapping(run.result), 'self_heal_v1': receipt}
    ContentFactoryRun.objects.filter(pk=run.pk).update(result=result)
    run.result = result


def _alert(run, reason, *, details=None):
    from .founder_journey_alerts import queue_founder_journey_alert
    return queue_founder_journey_alert(organization=run.organization, alert_reason=reason, run=run, details=details)


def _execute_run(run, decision, *, now):
    if policy_mode(run.organization) != 'policy':
        return {'status': 'refused'}
    if decision.action == 'stop':
        if decision.cap:
            # The engine's own stop code; recorded beside the original (B2), never over it.
            code = 'SELF_HEAL_DEADLINE_REACHED' if decision.cap == 'wall' else 'SELF_HEAL_ATTEMPTS_EXHAUSTED'
            with transaction.atomic():
                current = ContentFactoryRun.objects.select_for_update().only('result').get(pk=run.pk)
                saved = mapping(current.result)
                original = _code(saved)
                if preserve_code_enabled():
                    # B2: the original cause is never overwritten; the stop sits beside it.
                    heal = {**mapping(saved.get('self_heal_v1')),
                            'stop': {'code': code, 'cap': decision.cap, 'at': now.isoformat()}}
                    ContentFactoryRun.objects.filter(pk=run.pk).update(result={**saved, 'self_heal_v1': heal})
                else:
                    ContentFactoryRun.objects.filter(pk=run.pk).update(result={**saved, 'error_code': code})
            _alert(run, 'self_heal_capped', details=_stop_details(run.organization, original, decision.cap, code))
        else:
            _alert(run, 'codeless_terminal' if _code(mapping(run.result)) == 'TERMINAL_CODE_MISSING' else 'our_team_item')
        return {}
    from .vibe_marketing_views import _call_content_factory_run_action
    key = f'{run.run_id}:{decision.attempt}'
    outcome = _call_content_factory_run_action(run_id=run.run_id, workflow=run.workflow, action='resume',
        payload={'self_heal_key': key}, transport_errors_are_pending=True)
    ack = mapping(mapping(outcome).get('self_heal_resume'))
    identity = {'version': 1, 'run_id': run.run_id, 'key': key, 'intent': 'resume'}
    if type(ack.get('version')) is int and ack == {**identity, 'state': 'refused'}:
        # CF keeps this answer for this key, so sending the same attempt again can never help. Either
        # nothing can, or the next attempt is due after its own pause.
        return _RUN_RESUME_REFUSED if outcome.get('reason') in FINAL_REFUSALS else _RUN_RESUME_DECLINED
    if ack != {**identity, 'state': 'accepted'}:
        # Older CF versions ignored these keys and could accidentally queue
        # ordinary work. Only the exact durable task reservation acknowledges
        # policy intent; uncertainty keeps this same attempt and charge held.
        return {**mapping(outcome), 'status': 'action_pending', 'dispatch_state': 'pending'}
    return outcome


def _stop_details(organization, original, cap, code):
    """Alert details for an engine stop: the original code, its class, the cap and the stop code (B2)."""
    entry = registry_policy.effective_entry(original, organization) if original else None
    return {'cap': cap, 'stop_code': code, 'original_code': original or 'none',
            'failure_class': mapping(entry).get('failure_class') or 'unregistered'}


def apply(run, decision, *, now=None):
    """Record a decision and perform its due action once per reserved attempt."""
    now = now or timezone.now()
    organization = run.organization
    if organization is None:
        return {'status': 'refused', 'detail': 'Not available yet.'}
    if decision.mode == 'observe' or policy_mode(organization) != 'policy':
        # Only said, never done: no run snapshot or workflow authority is changed.
        result = mapping(run.result)
        logger.info('self_heal_observed org=%s run=%s code=%s action=%s', organization.pk,
                    run.run_id, _code(result), decision.action)
        return {'version': 1, 'mode': 'observe', 'code': _code(result), 'last_action': decision.action,
                'attempts': _count(mapping(result.get('self_heal_v1')).get('attempts'))}
    with transaction.atomic():
        current = ContentFactoryRun.objects.select_for_update(of=('self',)).select_related('organization').get(pk=run.pk)
        if current.organization_id != organization.pk:
            return {'status': 'refused', 'detail': 'The startup changed.'}
        # The candidate query already read the run's failure time; reuse it so
        # decide() and the receipt below do not query the steps again (B1).
        known = getattr(run, '_failed_step_at', _UNREAD)
        current._failed_step_at = known if known is not _UNREAD else run_failed_step_at(current)
        old = mapping(mapping(current.result).get('self_heal_v1'))
        pending = mapping(old.get('pending_action'))
        retransmit = (pending.get('state') in {'reserved', 'uncertain'} and pending.get('attempt') == decision.attempt
                      and pending.get('action') == decision.action
                      and (stamp(pending.get('lease_until')) or now) <= now)
        if _count(old.get('attempts')) >= decision.attempt and not retransmit:
            return old
        fresh = decide(current, now=now)
        if (fresh.action, fresh.attempt, fresh.cap) != (decision.action, decision.attempt, decision.cap):
            return old
        failed_at = min(run_failed_at(current) or now, now)
        code = _code(mapping(current.result))
        receipt = {**old, 'version': 1, 'mode': 'policy', 'code': code,
            'policy': mapping(registry_policy.effective_entry(code, organization)).get('retry_policy'),
            'attempts': _count(old.get('attempts')), 'first_failed_at': old.get('first_failed_at') or failed_at.isoformat(),
            'next_at': decision.at.isoformat() if decision.at else None, 'capped': bool(decision.cap),
            'history': list(old.get('history') or [])[-10:]}
        if decision.at and decision.at > now:
            _write_locked_run(current, receipt)
            return receipt
        if decision.action in {'observe', 'await_owner', 'none'}:
            receipt.update(last_action=decision.action, next_at=(now + timedelta(hours=1)).isoformat()
                           if decision.action == 'observe' and decision.reason == 'waiting' else None)
            if decision.action == 'await_owner' and class_before_wall_enabled():
                # No wall on a founder ask (B1): look again tomorrow.
                receipt['next_at'] = (now + AWAIT_OWNER_RECHECK).isoformat()
            elif decision.action == 'await_owner':
                receipt['next_at'] = ((stamp(receipt['first_failed_at']) or now)
                                      + timedelta(hours=registry_policy.limits()['wall_hours'])).isoformat()
            _write_locked_run(current, receipt)
            return receipt
        receipt.update(attempts=decision.attempt, last_action=decision.action, last_action_at=now.isoformat(),
                       next_at=(now + timedelta(minutes=registry_policy.limits()['backoff_minutes'][min(decision.attempt, 6)])).isoformat()
                       if decision.action in ACTIONS else None)
        if not retransmit:
            receipt['history'] = (receipt['history'] + [{'at': now.isoformat(), 'action': decision.action,
                                                     'code': receipt['code'], 'attempt': decision.attempt}])[-10:]
        if decision.action in ACTIONS:
            lease_claim = uuid4().hex
            receipt['pending_action'] = {'state': 'reserved', 'claim': lease_claim, 'action': decision.action,
                                         'attempt': decision.attempt, 'reason': decision.reason,
                                         'lease_until': (now + timedelta(minutes=2)).isoformat()}
        _write_locked_run(current, receipt)
    outcome = {}
    try:
        outcome = _execute_run(current, decision, now=now)
        uncertain = isinstance(outcome, dict) and (outcome.get('content_factory_transport_error')
            or outcome.get('dispatch_state') == 'pending'
            or outcome.get('content_factory_status_code', 200) >= 400 or outcome.get('status') in {'action_pending', 'blocked', 'refused'})
    except Exception:
        uncertain = True
        logger.warning('self_heal_action_pending run_id=%s action=%s', current.run_id, decision.action, exc_info=True)
    if decision.action in ACTIONS:
        with transaction.atomic():
            locked = ContentFactoryRun.objects.select_for_update().get(pk=current.pk)
            if locked.organization_id != organization.pk:
                return {'status': 'refused', 'detail': 'The startup changed.'}
            receipt = mapping(mapping(locked.result).get('self_heal_v1'))
            pending = mapping(receipt.get('pending_action'))
            # A stale reply says nothing about the lease that replaced it.
            if pending.get('attempt') == decision.attempt and pending.get('claim') == lease_claim:
                receipt['pending_action'] = {**pending, 'state': 'uncertain' if uncertain else 'accepted'}
                if outcome is _RUN_RESUME_REFUSED:
                    # The next sweep stops it, like every run that has no way on.
                    receipt['pending_action'].update(state='refused')
                    receipt.update(next_at=now.isoformat())
                elif outcome is _RUN_RESUME_DECLINED:
                    receipt['pending_action'].update(state='declined')
                elif (uncertain and mapping(outcome).get('reconciliation_required') is True
                        and outcome.get('reason') == 'policy_resume_dispatch_uncertain'):
                    due = now + timedelta(hours=24)
                    receipt['pending_action'].update(state='reconciliation_required', owner='staff',
                                                     reason=outcome['reason'], reconcile_by=due.isoformat())
                    receipt.update(last_action='none', next_at=None)
                    transaction.on_commit(lambda: _alert(locked, 'resume_reconciliation_required'))
                _write_locked_run(locked, receipt)
    return receipt


def _candidates(now, limit):
    from .founder_journey_alerts import FounderJourneyAlertConfigError, alerts_since, founder_run_q
    try:
        # The alerts' history horizon: older failures are history, never swept (B1).
        since = alerts_since()
    except FounderJourneyAlertConfigError:
        logger.warning('self_heal_candidates_skipped reason=alerts_since_invalid')
        return []
    # Scheduler runs are background work: never self-healed, alerted or charged (A2).
    # Nor is a run whose draft was kept: trying it again could only write a second article nobody asked for.
    # Nor one from before P2 applied to its startup (p2_foundation.STAMP_KEY), nor an article that was to be written
    # for a website (founder_articles.runs.marked).
    query = ContentFactoryRun.objects.filter(founder_run_q(), workflow__in=ARTICLE_WORKFLOWS | RESEARCHES,
        organization__isnull=False, created_at__gte=since, founder_article__isnull=True,
        run_request__self_heal_policy_v1__cohort='p2',
        status__in=['failed', 'blocked']).select_related('organization')
    query = query.filter(Q(workflow__in=RESEARCHES) | Q(run_request__saved_article=True))
    # A marked test organisation (F1) is MLAI's own test traffic: never self-healed
    # or alerted, so a red fixture stays red.
    from .founder_test_orgs import exclude_test_orgs
    query = exclude_test_orgs(query)
    return list(query
        .filter(Q(result__self_heal_v1__next_at__isnull=True) | Q(result__self_heal_v1__next_at__lte=now.isoformat()))
        .filter(Q(result__self_heal_v1__last_action__isnull=True) | ~Q(result__self_heal_v1__last_action__in=['stop', 'none']))
        .annotate(_failed_step_at=Subquery(_failed_step_at().filter(run=OuterRef('pk')).values('completed_at')[:1]))
        .order_by('updated_at', 'pk')[:limit])


def run_policy_sweep(now=None, limit=None):
    """Read a bounded candidate batch and apply due decisions independently."""
    now = now or timezone.now()
    limit = max(1, min(int(limit or getattr(settings, 'ARTICLES_SELF_HEAL_SWEEP_LIMIT', 50)), 500))
    rows = _candidates(now, limit)
    summary = {'checked': len(rows), 'applied': 0, 'observed': 0, 'errors': 0}
    for run in rows:
        try:
            decision = decide(run, now=now)
            apply(run, decision, now=now)
            summary['applied' if decision.mode == 'policy' else 'observed'] += 1
        except Exception:
            summary['errors'] += 1
            logger.warning('self_heal_candidate_failed run_id=%s', run.run_id, exc_info=True)
    return summary
