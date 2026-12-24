"""What a list of startups needs from the database, read for all of them together.

A page that shows every startup of an account used to ask nine questions for each of them, so somebody with thirty
startups waited for three hundred answers. Here the whole list costs five. A startup that isn't part of a list is read
by itself, as before.
"""
from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q, prefetch_related_objects

from . import membership
from .models import VibeRaisingCompany
from .profile_fields import BRANDING_KEY, PROFILE_KEY


class ReadTogether:
    """``settings_of`` one startup and whether its ``monthly`` updates are on, for ``companies`` read together."""

    def __init__(self, companies):
        from content_factory.models import OrganizationContentConfig
        from startup_updates.models import UserStartupBinding

        companies = [company for company in companies if company.organization_id]
        organizations = {company.organization_id for company in companies}
        prefetch_related_objects(companies, "profile", "organization__startup_profile")
        # Two short parts of a row that can be very long.
        parts = OrganizationContentConfig.objects.filter(organization_id__in=organizations).values_list(
            "organization_id", f"pillar_strategy__{PROFILE_KEY}", f"pillar_strategy__{BRANDING_KEY}")
        self._settings = {organization: {PROFILE_KEY: profile, BRANDING_KEY: branding} for organization, profile, branding in parts}

        wanted = set(UserStartupBinding.objects.filter(organization_id__in=organizations, monthly_updates_enabled=True)
                     .values_list("organization_id", "user_id"))
        shared = {company.pk: company.organization_id for company in companies
                  if company.membership_policy == VibeRaisingCompany.SHARED_ACCESS}
        self.monthly = {company.pk for company in companies if company.pk not in shared and company.profile_id
                        and (company.organization_id, company.profile.user_id) in wanted}
        people = membership.active_memberships_of(shared).values_list("company_id", "user_id") if shared else ()
        self.monthly |= {company for company, user in people if (shared[company], user) in wanted}

    def settings_of(self, company):
        """The part of ``pillar_strategy`` that a startup's own page shows; empty when nothing was saved."""
        return self._settings.get(company.organization_id, {})


def with_no_other_claim(companies):
    """Mark each of ``membership.companies_for_user`` that can be nobody else's as ``no_other_claim``.

    A shared startup is in that list only for its members. One from before teams belongs to its founder when no other
    company stands on the same organization and no team was ever saved there. About every other startup
    ``services.user_may_use_organization`` has to decide.
    """
    from content_factory.models import OrganizationContentConfig

    others = VibeRaisingCompany.objects.filter(organization_id=OuterRef("organization_id")).exclude(pk=OuterRef("pk"))
    teams = OrganizationContentConfig.objects.filter(
        organization_id=OuterRef("organization_id"), pillar_strategy__has_key="startup_team")
    return companies.annotate(no_other_claim=ExpressionWrapper(
        Q(membership_policy=VibeRaisingCompany.SHARED_ACCESS) | ~Exists(others) & ~Exists(teams), output_field=BooleanField()))
