"""Founder opt-in billing; requesting identity stays on every ledger entry."""
from django.db import transaction
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import APIView

from .billing import mask_billing_email
from .website_contract import WebsiteAuthorityError


class _BalanceUnavailable(APIException):
    status_code = 503
    default_detail = "The available points could not be checked. Please try again."


def billing_user_for_organization(organization, requester):
    """Use an opted-in, active founder account, otherwise the requesting account."""
    payer = getattr(organization, "billing_user", None)
    if payer is None:
        return requester
    from founder_tools.membership import has_membership, shared_workspace

    workspace = shared_workspace(organization)
    payer_has_access = (has_membership(payer, workspace) if workspace else
                        organization.founder_companies.filter(profile__user_id=payer.pk).exists())
    if not payer.is_active or not payer_has_access:
        raise WebsiteAuthorityError("company_billing_founder_unavailable",
            "The company billing founder is unavailable. Ask a founder to update company billing.", status=409)
    return payer


def resolve_content_billing_user(requester, domain):
    """Apply company billing only after the requester's ordinary tenant checks."""
    from organizations.models import Organization
    from founder_tools.services import user_may_use_organization
    from .billing import normalize_content_factory_domain
    organization = Organization.objects.select_related("billing_user").filter(domain=normalize_content_factory_domain(domain)).first()
    if organization is None:
        return requester
    if not user_may_use_organization(requester, organization):
        from founder_tools.startup_team import member_may_spend
        if not member_may_spend(requester, organization):
            return requester
    return billing_user_for_organization(organization, requester)


def other_founder_has_points(organization, requester, required):
    """Report availability only; never expose another founder's balance or identity."""
    from roo.services import PointsService
    for company in organization.founder_companies.filter(profile__user__is_active=True).exclude(profile__user_id=requester.pk).select_related("profile__user")[:20]:
        balance = PointsService.get_balance(company.profile.user)
        if int(balance.get("digital_service_balance_microroo") or 0) >= required * 1_000_000:
            return True
    return False


def billing_summary(organization, requester, *, supports_private_balance=True):
    """Quote the price and affordability. Only the payer may see their balance or contact."""
    from roo.services import PointsService
    from .billing import get_content_factory_article_cost_points
    from .first_article_entitlement import entitlement_state
    from founder_tools.services import user_may_use_organization
    from founder_tools.membership import shared_workspace

    payer = resolve_content_billing_user(requester, organization.domain)
    own = payer.pk == requester.pk
    if not own and not supports_private_balance:
        # Older clients require an integer or turn null into zero. Do not
        # substitute the requester's wallet or even read the other wallet.
        return None
    owner = own and not shared_workspace(organization) and user_may_use_organization(requester, organization)
    # The phone app takes the price of an idea's article from here.
    free = entitlement_state(organization, requester)["free"]
    cost = 0 if free else get_content_factory_article_cost_points(organization.domain, user=requester)
    if own or cost:
        balance = PointsService.get_balance(payer)
        micros = balance.get("digital_service_balance_microroo") if isinstance(balance, dict) else None
        if type(micros) is not int or micros < 0:
            raise _BalanceUnavailable()
        points = micros // 1_000_000
    else:
        points = None
    account = mask_billing_email(requester.email)
    return {"setupPoints": 0, "articlePoints": cost, "balance": points if own else None,
        "signedInAccount": account,
        "billingAccount": account if own else "Company points",
        "companyBillingEnabled": not own or organization.billing_user_id == requester.pk,
        "billingFounderIsYou": own,
        "canPrepare": True, "canGenerate": not cost or points >= cost,
        "otherFounderHasPoints": other_founder_has_points(organization, requester, cost) if owner and points < cost else False}


def _summary_response(request, organization):
    try:
        summary = billing_summary(organization, request.user,
            supports_private_balance=request.query_params.getlist("billing_privacy") == ["1"])
    except WebsiteAuthorityError as exc:
        return Response(exc.as_dict(), status=exc.status)
    if summary is None:
        return Response({"code": "company_billing_private",
            "detail": "This startup uses company points. Update the app to review article costs."}, status=409)
    return Response({"companyBilling": summary})


class CompanyBillingView(APIView):
    """A founder may opt in their own account, or remove their prior opt-in."""
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def get(self, request):
        from .vibe_marketing_views import startup_of_request
        context, error = startup_of_request(request)
        if error:
            return error
        return _summary_response(request, context.organization)

    def post(self, request):
        from organizations.models import Organization
        from .vibe_marketing_views import startup_of_request
        context, error = startup_of_request(request)
        if error:
            return error
        if not isinstance(request.data.get("opt_in"), bool):
            return Response({"code": "billing_opt_in_required", "detail": "Choose whether your account will pay for company articles."}, status=400)
        with transaction.atomic():
            organization = Organization.objects.select_for_update().get(pk=context.organization.pk)
            if organization.billing_user_id not in (None, request.user.pk):
                return Response({"code": "billing_founder_already_set", "detail": "The current billing founder must opt out before another founder can opt in."}, status=409)
            organization.billing_user = request.user if request.data["opt_in"] else None
            organization.save(update_fields=["billing_user"])
        return _summary_response(request, organization)
