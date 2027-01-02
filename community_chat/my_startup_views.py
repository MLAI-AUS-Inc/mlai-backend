"""Allowlisted My startup APIs for revocable Chat account sessions."""
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from founder_tools.my_startup.api import MyStartupAuthentication, MyStartupViewMixin
from content_factory.company_billing import CompanyBillingView as ContentCompanyBillingView
from content_factory import vibe_marketing_views as marketing
from content_factory import notification_channel_views as notifications
from core.views import CurrentUserView
from founder_tools import membership, views as founder
from founder_tools.models import VibeRaisingCompany
from founder_tools.services import user_may_use_organization
from integrations.api_views_connectors import ConnectorSourcesStatusView
from roo.views import CurrentUserBalanceView
from roo.wallet_activity import wallet_activity


# Exact facade identities, never inherited attributes or the legacy adapters.
MEMBER_ACCESS = {
    ('community_chat.my_startup_reviewed_views', 'ReviewedWorkspaceView'): {'GET': 'write_articles', 'HEAD': 'write_articles'},
    ('community_chat.my_startup_reviewed_views', 'ReviewedLibraryView'): {'POST': 'read'},
    ('community_chat.my_startup_reviewed_views', 'ReviewedReceiptView'): {'GET': 'read', 'HEAD': 'read'},
    ('community_chat.my_startup_reviewed_views', 'ReviewedControlView'): {'POST': 'write_articles'},
    ('community_chat.my_startup_reviewed_views', 'ReviewedQuoteView'): {'POST': 'write_articles'},
    ('community_chat.my_startup_reviewed_views', 'ReviewedOrderView'): {'POST': 'write_articles'},

    ('community_chat.my_startup_research_views', 'ArticleBriefsView'): {
        'GET': 'read', 'HEAD': 'read', 'POST': 'write_articles'},
    ('community_chat.my_startup_research_views', 'ArticleBriefView'): {
        'GET': 'read', 'HEAD': 'read', 'PATCH': 'write_articles', 'DELETE': 'write_articles'},
    ('community_chat.my_startup_views', 'CompaniesView'): {'GET': 'read', 'HEAD': 'read'},
    ('community_chat.my_startup_journey_views', 'FounderJourneyView'): {'GET': 'read', 'HEAD': 'read'},
    ('community_chat.my_startup_views', 'RunView'): {'GET': 'read', 'HEAD': 'read'},
    ('community_chat.my_startup_views', 'ArticleView'): {'GET': 'read', 'HEAD': 'read', 'POST': 'write_articles'},
    ('founder_articles.views', 'ArticlesView'): {'GET': 'read', 'HEAD': 'read'},
    ('founder_articles.views', 'ArticleView'): {'GET': 'read', 'HEAD': 'read'},
    ('founder_articles.views', 'ArticleCopyView'): {'GET': 'read', 'HEAD': 'read'},
    ('founder_articles.views', 'ArticlePageActionView'): {'POST': 'write_articles'},
    ('founder_articles.views', 'ArticlePrepareView'): {'POST': 'write_articles'},
    ('founder_articles.views', 'ArticleBuiltView'): {'GET': 'read', 'HEAD': 'read', 'POST': 'write_articles'},
    ('website_adapter.founder_views', 'PublishingView'): {'GET': 'read', 'HEAD': 'read', 'POST': 'publish'},
    ('website_adapter.founder_views', 'WebsiteView'): {'GET': 'read', 'HEAD': 'read'},
    ('website_adapter.founder_views', 'LeavingView'): {'GET': 'read', 'HEAD': 'read', 'POST': 'publish'},
    ('founder_tools.startup_team_views', 'TeamView'): {'GET': 'read', 'HEAD': 'read'},
    ('founder_tools.startup_team_views', 'TeamMemberView'): {'PATCH': 'read', 'DELETE': 'read'},
}


class MyStartupAccess(MyStartupViewMixin):
    """Reject ambiguous scope before calling the existing domain API."""
    authentication_classes = (MyStartupAuthentication,)
    permission_classes = (IsAuthenticated,)
    requires_company = True
    account_scoped_reads = False

    def dispatch(self, request, *args, **kwargs):
        self._team_context_token = None
        try:
            return super().dispatch(request, *args, **kwargs)
        finally:
            if self._team_context_token is not None:
                from founder_tools.startup_team import reset_member_context
                reset_member_context(self._team_context_token)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.company = None
        # Recovery must remain reachable with a stale/deleted/foreign selection.
        # Only explicitly account-scoped reads ignore company hints; writes and
        # every company operation retain the scope and ownership checks below.
        if self.account_scoped_reads and request.method in {"GET", "HEAD"}:
            return
        if not isinstance(request.data, dict):
            raise ValidationError("Provide a request object.")
        values = [value for source in (request.query_params, request.data)
                  for key in ("company_id", "companyId")
                  for value in (source.getlist(key) if hasattr(source, "getlist") else [source.get(key)])
                  if value]
        if kwargs.get("company_id"):
            values.append(kwargs["company_id"])
        try:
            ids = {str(UUID(str(value))) for value in values}
        except (ValueError, TypeError, AttributeError):
            raise ValidationError({"companyId": "Choose a valid startup."})
        if len(ids) > 1:
            raise ValidationError({"companyId": "Request startup selections do not match."})
        create_new = request.data.get("createNew", request.data.get("create_new")) in (True, "true", "1")
        if create_new and ids:
            raise ValidationError({"companyId": "New startup requests must not include an existing startup."})
        self.company = None
        if not ids:
            if self.requires_company and not (getattr(self, "allows_creation", False) and create_new):
                raise ValidationError({"companyId": "Choose a startup."})
            return
        try:
            self.company = get_object_or_404(membership.companies_for_user(request.user), pk=next(iter(ids)))
        except (ValueError, TypeError, DjangoValidationError, Http404):
            from founder_tools import startup_team as teams
            need = MEMBER_ACCESS.get((type(self).__module__, type(self).__name__), {}).get(request.method)
            if (type(self).__module__, type(self).__name__, request.method) == ('website_adapter.founder_views', 'DirectoryView', 'POST'):
                # Legacy publish rights cover only visitor checks, never a website decision.
                if request.data.get('action') == 'verify':
                    need = 'publish'
            if not teams.enabled() or need is None:
                raise NotFound('Startup not found.') from None
            passive = request.method in {"GET", "HEAD"}
            context = teams.member_context(request.user, next(iter(ids)), need='read', passive=passive)
            if context is None:
                raise NotFound('Startup not found.') from None
            if kwargs.get('run_id'):
                from workflow_runs.models import ContentFactoryRun
                if not ContentFactoryRun.objects.filter(
                        run_id=kwargs['run_id'], organization=context.organization, workflow__in=teams.ARTICLE_WORKFLOWS).exists():
                    raise NotFound('Startup not found.') from None
            if need != 'read':
                context = teams.member_context(request.user, next(iter(ids)), need=need)
                if context is None:
                    raise NotFound('Startup not found.') from None
            self.company, self.startup_context = context.company, context
            self._team_context_token = teams.bind_member_context(context, need=need)
            return
        if self.company.organization_id and not user_may_use_organization(request.user, self.company.organization):
            raise NotFound("Startup not found.")

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def handle_exception(self, exc):
        from founder_tools.services import CompanyDomainClaimedError
        if isinstance(exc, CompanyDomainClaimedError):
            from founder_tools.startup_team import claim_join_reference
            nonce = claim_join_reference(user=self.request.user, organization=exc.organization)
            response = super().handle_exception(exc)
            if nonce:
                response.data = {**response.data, 'joinReference': nonce}
            return response
        return super().handle_exception(exc)


class AccountView(MyStartupAccess, CurrentUserView):
    passive_session_read = True
    startup_read_bucket = "bootstrap"
    requires_company = False
    account_scoped_reads = True


class BalanceView(MyStartupAccess, CurrentUserBalanceView):
    passive_session_read = True
    passive_read = True
    startup_read_bucket = "bootstrap"
    requires_company = False


class PointsActivityView(MyStartupAccess, APIView):
    requires_company = False

    def get(self, request):
        return Response(wallet_activity(
            request.user,
            scope=request.query_params.get("filter", "all"),
            cursor=request.query_params.get("cursor", ""),
        ))


class FounderBootstrapView(MyStartupAccess, founder.FounderToolsBootstrapView):
    startup_read_bucket = "bootstrap"
    requires_company = False


class ProfileView(MyStartupAccess, founder.FounderToolsProfileView):
    passive_session_read = True
    startup_read_bucket = "bootstrap"
    requires_company = False
    account_scoped_reads = True

    def get(self, request):
        from content_factory.founder_journey_cohort import account_payload
        from founder_tools.serializers import FounderProfileSerializer

        from .startup_dashboard import dashboard_payload, read_profile

        dashboard = request.query_params.get("dashboard") == "1"
        profile = read_profile(request.user) if dashboard else founder.get_or_create_founder_profile(request.user)
        serializer = FounderProfileSerializer(profile, context={"startup_owner_only": True})
        payload = {**serializer.data, "founderJourney": account_payload(request.user)}
        if dashboard:
            payload["dashboard"] = dashboard_payload(request.user, serializer.startup_companies(profile),
                                                     payload["companies"])
        from content_factory import website_research
        if website_research.enabled():
            payload["websiteResearchVersion"] = 1
        from content_factory.startup_intake import capabilities
        intake = capabilities()
        if intake:
            payload["startupIntake"] = intake
        response = Response(payload, status=200)
        from founder_tools.startup_team import enabled
        if (enabled() or any(row.get("accessPolicy") == "shared" for row in payload["companies"])) and response.status_code == 200 and isinstance(response.data, dict):
            response.data = {**response.data, 'teamAvailable': True}
        return response


class CompaniesView(MyStartupAccess, founder.FounderToolsCompanyView):
    passive_session_read = True
    supports_intake = True
    requires_company = False
    account_scoped_reads = True

    def get(self, request):
        from founder_tools.serializers import FounderProfileSerializer
        if request.query_params.get("attempt") == "1":
            from founder_tools.startup_intake import attempt_response
            return attempt_response(request)

        from .startup_dashboard import read_profile

        profile = (read_profile(request.user) if request.query_params.get("dashboard") == "1"
                   else founder.get_or_create_founder_profile(request.user))
        payload = FounderProfileSerializer(profile, context={"startup_owner_only": True}).data
        response = Response(payload["companies"], status=200)
        from founder_tools.startup_team import member_companies
        if response.status_code == 200:
            members = member_companies(request.user)
            if members and isinstance(response.data, dict):
                response.data = {**response.data, 'companies': [*response.data.get('companies', []), *members]}
            elif members and isinstance(response.data, list):
                response.data = [*response.data, *members]
        return response

    def post(self, request):
        if self.company is not None and not (request.data.get("companyId") or request.data.get("company_id")):
            raise ValidationError({"companyId": "Include the selected startup in the save request."})
        if any(key in request.data for key in ("githubRepo", "github_repo", "articleDeliveryMode",
                "article_delivery_mode", "dailyDiscoveryEnabled", "daily_discovery_enabled")):
            raise ValidationError("Manage GitHub in Connections and article preferences in Articles.")
        if "researchVersion" in request.query_params:
            raise ValidationError("Include the review version in the save request.")
        if any(key in request.data for key in ("researchVersion", "siteRevision", "reviewVersion", "researchAction")):
            from content_factory.intake_review import save
            return save(request, self.company)
        response = super().post(request)
        if response.status_code == 409 and isinstance(response.data, dict) and response.data.get('code') == 'company_domain_claimed':
            from founder_tools.services import claimed_organization
            from founder_tools.startup_team import claim_join_reference
            from founder_tools.one_field_start import one_field_create_requested, prepare_body
            body = prepare_body(request.data)[0] if one_field_create_requested(request.data) else request.data
            domain = (body or {}).get('domain')
            if request.data.get("intakeVersion") == 1:
                from founder_tools.website_address import submitted
                address = submitted(request.data)
                domain = address.host if address else None
            organization = claimed_organization(domain)
            from founder_tools.startup_team import enabled
            if not enabled() and request.data.get("intakeVersion") == 1:
                return response
            nonce = claim_join_reference(user=request.user, organization=organization)
            if nonce:
                response.data = {**response.data, 'joinReference': nonce}
        return response


class ActiveCompanyView(MyStartupAccess, founder.FounderToolsActiveCompanyView):
    @transaction.atomic
    def post(self, request):
        """A deliberate switch persists only the selection, never a new organisation."""
        from founder_tools.models import VibeRaisingProfile
        from founder_tools.profile_fields import visible_companies
        from founder_tools.serializers import FounderActiveCompanySerializer, FounderProfileSerializer

        command = FounderActiveCompanySerializer(data=request.data)
        command.is_valid(raise_exception=True)
        company = membership.lock_company_edit(request.user, self.company)
        if not visible_companies(membership.companies_for_user(request.user).filter(pk=company.pk)).exists():
            raise ValidationError("Save this startup before selecting it.")
        if company.organization_id and not user_may_use_organization(request.user, company.organization):
            raise NotFound("Startup not found.")
        profile, _ = VibeRaisingProfile.objects.select_for_update().get_or_create(
            user=request.user, defaults={"role": VibeRaisingProfile.ROLE_FOUNDER})
        if profile.active_company_id != company.pk:
            profile.active_company = company
            profile.save(update_fields=["active_company", "updated_at"])
        return Response(FounderProfileSerializer(profile, context={"startup_owner_only": True}).data)


class BootstrapView(MyStartupAccess, marketing.VibeMarketingBootstrapView):
    passive_session_read = True
    startup_read_bucket = "bootstrap"

    def get(self, request):
        if request.query_params.get("view") == "dashboard":
            from .startup_dashboard import task_summary
            return Response(task_summary(self.company, request.user))
        return super().get(request)


class SettingsView(MyStartupAccess, marketing.VibeMarketingSettingsView):
    def put(self, request):
        if "githubRepo" in request.data or "github_repo" in request.data:
            raise ValidationError({"githubRepo": "Select the repository in Connections."})
        return super().put(request)


class ResearchView(MyStartupAccess, marketing.VibeMarketingAutofillView):
    passive_session_read = True
    allows_creation = True

    def get(self, request):
        from content_factory.startup_intake import review_response
        from content_factory.intake_review import read
        query = request.query_params
        if (query.getlist("review") != ["1"] or query.getlist("summary") not in ([], ["1"])
                or query.getlist("researchVersion") not in ([], ["1"])):
            raise ValidationError("Choose a supported website review.")
        if "researchVersion" in query:
            return read(request, self.company)
        return review_response(request, self.company)

    def post(self, request):
        if not marketing._request_flag(request, "draft_only", "draftOnly"):
            raise ValidationError({"draftOnly": "Research must return suggestions for review."})
        if "researchVersion" in request.query_params:
            raise ValidationError("Include the review version in the command.")
        if any(key in request.data for key in ("researchVersion", "siteRevision", "reviewVersion", "researchAction")):
            from content_factory.intake_review import action
            return action(request, self.company)
        return super().post(request)


class AvatarView(MyStartupAccess, marketing.VibeMarketingCompanyAvatarView):
    pass


class AuthorPhotoPreviewView(MyStartupAccess, marketing.VibeMarketingAuthorPhotoPreviewView):
    pass


class LocationsView(MyStartupAccess, marketing.VibeMarketingLocationLookupView):
    requires_company = False


class AbnsView(MyStartupAccess, marketing.VibeMarketingAbnLookupView):
    requires_company = False


class RunView(MyStartupAccess, marketing.VibeMarketingRunView):
    startup_read_bucket = "poll"


class CancelRunView(MyStartupAccess, marketing.VibeMarketingRunCancelView):
    pass


class NotificationChannelsView(MyStartupAccess, notifications.VibeMarketingNotificationChannelsView):
    pass


class NotificationChannelView(MyStartupAccess, notifications.VibeMarketingNotificationChannelDetailView):
    pass


class VerifyNotificationChannelView(MyStartupAccess, notifications.VibeMarketingNotificationChannelVerifyView):
    pass


class ResendNotificationChannelView(MyStartupAccess, notifications.VibeMarketingNotificationChannelResendView):
    pass


class LearnedRulesView(MyStartupAccess, marketing.VibeMarketingLearnedRulesView):
    pass


class LearnedRuleView(MyStartupAccess, marketing.VibeMarketingLearnedRuleDetailView):
    pass


class SourcesStatusView(MyStartupAccess, ConnectorSourcesStatusView):
    def get(self, request):
        # Reuse the Connections projection, including website account status and
        # per-startup Pulse defaults. This is one allowlisted read operation.
        from .startups.views import SourcesView
        delegate = SourcesView()
        delegate.company = self.company
        return delegate.get(request)


class CompanyBillingView(MyStartupAccess, ContentCompanyBillingView):
    """Permit a selected founder to opt in their own billing account."""


class ArticleView(MyStartupAccess, marketing.VibeMarketingArticleView):
    """Start a paid draft within the selected startup."""
