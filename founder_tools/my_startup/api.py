"""Chat-only adapters for the existing founder-owned business operations."""

from uuid import UUID

from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import IsAuthenticated

from community_chat.account_sessions import ACCESS_TOKEN_PREFIX
from community_chat.authentication import CommunityChatAccountAuthentication
from community_chat.throttles import StartupThrottleMixin

from .links import rewrite_payload


def pending_member_access_enabled():
    """Whether a member awaiting review may use My startup. Code default off."""
    return bool(getattr(settings, "MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED", False))


def require_my_startup_access(user):
    """Admit approved members and, with the switch on, members awaiting review.

    Decision 9: a name flagged for committee review holds only public posting,
    so a ``pending_review`` member keeps My startup while the founder journey
    is on. Incomplete, rejected and suspended members are refused exactly as
    ``require_community_access`` does.
    """
    from community_chat.models import CommunityMemberProfile
    from community_chat.onboarding import has_community_access, require_community_access

    if not pending_member_access_enabled():
        require_community_access(user)
        return
    if has_community_access(user):
        return
    if CommunityMemberProfile.objects.filter(
        user=user, status=CommunityMemberProfile.Status.PENDING,
    ).exists():
        return
    require_community_access(user)


def _is_billing_or_purchase_view(view):
    """Billing and points purchases stay approved-members-only (lazy imports)."""
    from content_factory.company_billing import CompanyBillingView
    from roo.views import CurrentUserPurchaseView

    from .purchases import StartupPurchaseCheckoutView, StartupPurchaseCreateView, StartupPurchaseView

    return isinstance(view, (
        CompanyBillingView, CurrentUserPurchaseView,
        StartupPurchaseCreateView, StartupPurchaseView, StartupPurchaseCheckoutView,
    ))


class MyStartupAuthentication(CommunityChatAccountAuthentication):
    """Reject explicit foreign credentials instead of falling back to cookies."""

    # require_my_startup_access below makes the admission decision instead.
    allow_pending_membership = True

    def authenticate(self, request):
        header = request.headers.get("Authorization", "")
        if header and not header.startswith(f"Bearer {ACCESS_TOKEN_PREFIX}"):
            raise AuthenticationFailed("Use your MLAI Chat account session.")
        result = super().authenticate(request)
        if result is not None:
            require_my_startup_access(result[0])
        return result


class MyStartupViewMixin(StartupThrottleMixin):
    authentication_classes = (MyStartupAuthentication,)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # A member awaiting review never reaches billing or purchases: they get
        # the same refusal the account authentication gave them before.
        if pending_member_access_enabled() and _is_billing_or_purchase_view(self):
            from community_chat.onboarding import require_community_access
            require_community_access(request.user)

    def get_permissions(self):
        return [IsAuthenticated(), *super().get_permissions()]

    def finalize_response(self, request, response, *args, **kwargs):
        from content_factory.founder_article_errors import decorate_article_error
        response = decorate_article_error(self, request, response)
        company_id = (
            request.query_params.get("company_id")
            or request.query_params.get("companyId")
            or ""
        )
        try:
            company_id = str(UUID(str(company_id))) if company_id else ""
        except ValueError:
            company_id = ""
        if hasattr(response, "data") and getattr(self, "rewrite_startup_links", True):
            response.data = rewrite_payload(response.data, company_id=company_id)
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "no-referrer"
        return super().finalize_response(request, response, *args, **kwargs)


def startup_view(view_class, initkwargs=None):
    """Reuse a reviewed APIView without mutating its legacy authentication."""
    bootstrap_views = {
        "CurrentUserView", "CurrentUserBalanceView", "FounderToolsBootstrapView",
        "FounderToolsProfileView", "VibeMarketingBootstrapView",
    }
    read_bucket = "bootstrap" if view_class.__name__ in bootstrap_views else (
        "poll" if view_class.__name__ == "VibeMarketingRunView" else "read"
    )
    adapted = type(
        f"MyStartup{view_class.__name__}",
        (MyStartupViewMixin, view_class),
        {
            "__module__": __name__,
            "__doc__": f"Chat account adapter for {view_class.__name__}.",
            "startup_read_bucket": read_bucket,
        },
    )
    return adapted.as_view(**(initkwargs or {}))
