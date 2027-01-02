"""Let a paid check finish after its founder has left.

A check of a big project takes hours, because the AI has a daily limit. A
founder's sign-in to Security lasts one hour, so the check would wait for them to
come back.

The scan service names a receipt and its check, never a person or a project.
Those come from the receipt, and only when its founder confirmed that the check
carries on alone. Every loan asks again whether the receipt is open, whether its
payer may still check this startup, and whether GitHub still lets them read the
project. It is one read-only token for that project, and it ends within an hour.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from . import (cybertest_checkout as checkout, cybertest_entry_views as entry, cybertest_github,
               cybertest_notifications as notices, cybertest_personal)
from .cybertest_entry import OWNER, EntryError
from .cybertest_personal_scope import personal_binding
from .cybertest_policy import CheckoutError
from .cybertest_views import ServiceView, _body

logger = logging.getLogger(__name__)
# The scan service closes a paused check after the same seven days.
CARRY_ON_FOR = timedelta(days=7)


def unfinished(row, now=None):
    """Whether this check still has work to do on its project.

    A free check settles when it pauses. With a saved partial report it goes on
    under the same receipt, and its later report does not change that receipt.
    """
    paused_free_check = (checkout.is_sponsored(row)
                         and (row.settlement or {}).get('basis') == 'sponsored_not_delivered'
                         and (row.delivery_evidence or {}).get('report', {}).get('persisted') is True)
    return (row.status in ('charged', 'started') and (row.settlement is None or paused_free_check)
            and row.phase_contract.get('phase') == 'basic'
            and (now or timezone.now()) < row.expires_at + CARRY_ON_FOR)


def still_open(row, now=None):
    """Whether this check may still work without its founder. `end` closes it for good."""
    return (row.pricing_snapshot or {}).get('continues_alone') is True and unfinished(row, now)


def _payer(row):
    """Who pays for this check and may still start one for this startup."""
    if row.user is None:
        raise CheckoutError('WRONG_ACCOUNT', 'The payer account is unavailable.', 403)
    checkout._payer(row, row.user)
    company_id = row.binding['mlai_company_id']
    if personal_binding(row.binding):
        identity = cybertest_personal.member_identity(row.user, company_id)
    else:
        entry._check_company_rollout(company_id)
        identity = entry.company_identity(row.user, company_id, provision=False)
    if identity.get('role', OWNER) != OWNER or identity['workspace_id'] != row.binding['workspace_id']:
        raise EntryError('ACCESS_CHANGED', 'Company access changed. Sign in again.', 403)
    return {key: identity[key] for key in ('user_id', 'company_id', 'workspace_id', 'company_name')}


def _allowed(checkout_id, audit_id):
    row = checkout._get(checkout_id)
    checkout._current_mode(row)
    checkout._audit(row, audit_id)
    if not still_open(row):
        raise CheckoutError('CHECK_CLOSED', 'This check waits for its founder or has ended.')
    return row, _payer(row)


def carry_on(checkout_id, audit_id):
    if not checkout.carries_on_alone():
        raise CheckoutError('CARRY_ON_UNAVAILABLE', 'Checks wait for their founder.', 503)
    row, identity = _allowed(checkout_id, audit_id)
    access = cybertest_github.carry_on(row.binding)
    # GitHub takes a while. A stop or a lost right in the meantime counts.
    if _allowed(checkout_id, audit_id)[1] != identity:
        raise EntryError('ACCESS_CHANGED', 'Company access changed. Sign in again.', 403)
    logger.info('cybertest_project_lent checkout=%s', row.pk)
    return {'identity': identity, **access}


@transaction.atomic
def end(checkout_id, audit_id, *, needs_founder=False, ended_early=False):
    """Lend nothing more: the report is ready, the founder stopped the check, it
    cannot carry on alone, or it ended before it was finished. In the last two
    cases its founder, who was told that they can leave, hears of it once."""
    row = checkout._get(checkout_id, lock=True)
    checkout._audit(row, audit_id)
    if (row.pricing_snapshot or {}).get('continues_alone') is True:
        if needs_founder and unfinished(row):
            notices.enqueue(row, notices.WAITING_TYPE)
        elif ended_early and ((row.settlement or {}).get('delivery') or {}).get('status') != 'full':
            notices.enqueue(row, notices.ENDED_TYPE)
        row.pricing_snapshot = {**row.pricing_snapshot, 'continues_alone': False}
        row.save(update_fields=['pricing_snapshot', 'updated_at'])
    return {'ended': True}


class CarryOnThrottle(SimpleRateThrottle):
    """One try needs one token. A receipt that asks more often is a fault."""
    rate = '20/hour'
    scope = 'cybertest_carry_on'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': view.kwargs['checkout_id']}


class CarryOnView(entry.EntryErrors, ServiceView):
    throttle_classes = [entry.EntryInspectServiceThrottle, CarryOnThrottle]

    def post(self, request, checkout_id):
        return Response(carry_on(checkout_id, _body(request, ['audit_id']).get('audit_id')))


class EndCarryOnView(ServiceView):
    throttle_classes = [entry.EntryInspectServiceThrottle]

    def post(self, request, checkout_id):
        data = _body(request, ['audit_id', 'needs_founder', 'ended_early'])
        return Response(end(checkout_id, data.get('audit_id'), needs_founder=data.get('needs_founder') is True,
                            ended_early=data.get('ended_early') is True))
