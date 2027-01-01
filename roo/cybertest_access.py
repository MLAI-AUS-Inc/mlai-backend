"""Who may open a startup's security checks: its owner, or a teammate who only reads."""
from django.conf import settings

from founder_tools import membership
from founder_tools.models import VibeRaisingCompany

from .cybertest_entry import OWNER, READER
from .cybertest_personal_scope import personal_binding
from .cybertest_policy import CheckoutError


def teammates_may_read():
    """Off, Security belongs to the owner alone and nobody is given a role."""
    return getattr(settings, 'CYBERTEST_MEMBER_READ_ENABLED', False) is True


def company_access(user, company_id):
    """The startup with this person's role in it, or ``(None, None)``.

    The owner is the person whose profile holds the startup's record. They start,
    carry on, stop and pay for checks. A teammate is an active member by the rule
    that the rest of My startup uses, and only reads.
    """
    company = VibeRaisingCompany.objects.select_related('organization').filter(
        pk=company_id, profile__user=user).first()
    if company is not None:
        return company, OWNER
    if teammates_may_read():
        company = membership.companies_for_user(user).filter(pk=company_id).first()
        if company is not None:
            return company, READER
    return None, None


def readable_companies(user, company_ids):
    """Which of these startups this person may open as a teammate."""
    if not company_ids or not teammates_may_read():
        return set()
    return set(membership.companies_for_user(user).filter(pk__in=company_ids).values_list('pk', flat=True))


def require_owner(binding):
    """Refuse a purchase for a startup that the payer can only read.

    The scan service already offers a teammate no checkout. This holds even if it does.
    """
    company_id = binding.get('mlai_company_id')
    if not company_id or personal_binding(binding) or not teammates_may_read():
        return
    if not VibeRaisingCompany.objects.filter(pk=company_id, profile__user=binding['mlai_user_id']).exists():
        raise CheckoutError('OWNER_REQUIRED', "Only the startup's owner can start a check.", 403)
