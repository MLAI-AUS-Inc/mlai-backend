"""A list of startups is read for all of them together, and says what reading them one by one says."""
from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from content_factory.founder_journey_cohort import account_payload
from content_factory.models import OrganizationContentConfig
from core.models import User
from organizations.models import Organization
from startup_updates.models import StartupProfile, UserStartupBinding

from . import membership
from .models import StartupMembership, VibeRaisingCompany, VibeRaisingProfile
from .profile_fields import BRANDING_KEY, PROFILE_KEY
from .serializers import FounderCompanySerializer, FounderProfileSerializer
from .services import user_may_use_organization


class ReadTogetherTests(TestCase):
    def setUp(self):
        self.ada, self.ben = self.person("ada"), self.person("ben")

    def person(self, name):
        user = User.objects.create_user(email=f"{name}@synthetic.test", first_name=name, email_verified_at=timezone.now())
        VibeRaisingProfile.objects.create(user=user, role="founder")
        return user

    def startup(self, name, founder=None, *, shared=False, settings=None, monthly=(), organization=None, days_ago=1, about=None):
        founder = founder or self.ada
        organization = organization or Organization.objects.create(name=name, domain=f"{name.lower()}.synthetic.test")
        company = VibeRaisingCompany.objects.create(name=name, profile=founder.vibe_raising_profile, organization=organization,
                                                    domain=organization.domain, avatar_url=f"https://{organization.domain}/old.png")
        VibeRaisingCompany.objects.filter(pk=company.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        if shared:
            membership.activate_new_company(company, founder)
        if settings is not None:
            OrganizationContentConfig.objects.update_or_create(organization=organization, defaults={"pillar_strategy": settings})
        if about:
            StartupProfile.objects.update_or_create(organization=organization, defaults=about)
        for user in monthly:
            UserStartupBinding.objects.create(user=user, organization=organization, monthly_updates_enabled=True)
        return company

    def every_kind(self):
        ada, ben = self.ada, self.ben
        team = {"version": 1, "owner_user_id": ada.pk, "members": []}
        self.startup("Plain")
        self.startup("Branded", settings={BRANDING_KEY: {"avatarUrl": "https://img.test/new.png"}, "pillars": [{"slug": "a"}],
                                          PROFILE_KEY: {"hasRevenue": "Yes", "founderProfiles": [{"name": "Ada", "linkedinUrl": ""}]}},
                     about={"founder_names": ["Ada"], "stage": "Seed", "short_description": "Kayak tours"}, monthly=[ada])
        self.startup("Logoless", settings={BRANDING_KEY: {"avatarUrl": ""}, PROFILE_KEY: "damaged"}, monthly=[ben])
        self.startup("Listed", settings=["not", "a", "strategy"])
        joined = self.startup("Joined", ben, shared=True, monthly=[ben])
        membership.admit(joined, ada, source="invite")
        left = self.startup("Left", shared=True, monthly=[ben])
        gone, _ = membership.admit(left, ben, source="invite")
        StartupMembership.objects.filter(pk=gone.pk).update(removed_at=timezone.now())
        # Two founders with the same organization: whoever came first has it.
        self.startup("Mine", organization=self.startup("Second", ben, days_ago=1).organization, days_ago=9)
        self.startup("Late", organization=self.startup("First", ben, days_ago=9).organization, days_ago=1)
        # A team that was saved before startups were shared says whose it is.
        self.startup("Owned", settings={"startup_team": team})
        self.startup("Given", settings={"startup_team": {**team, "owner_user_id": ben.pk}})
        self.startup("Broken", settings={"startup_team": None})
        self.startup("Research", settings={PROFILE_KEY: {"researchDraft": True}})
        VibeRaisingCompany.objects.create(name="Draft", profile=ada.vibe_raising_profile)

    def profile(self, user=None):
        return FounderProfileSerializer(user.vibe_raising_profile if user else self.ada.vibe_raising_profile,
                                        context={"startup_owner_only": True}).data

    def test_the_same_as_one_by_one(self):
        self.every_kind()
        for user, names in ((self.ada, {"Plain", "Branded", "Logoless", "Listed", "Joined", "Left", "Mine", "Owned", "Draft"}),
                            (self.ben, {"Joined", "First"})):
            one_by_one = [FounderCompanySerializer(company).data for company in membership.companies_for_user(user)
                          if company.name != "Research" and (
                              not company.organization_id or user_may_use_organization(user, company.organization))]
            together = self.profile(user)["companies"]
            self.assertEqual([dict(row) for row in together], [dict(row) for row in one_by_one])
            self.assertEqual({row["name"] for row in together}, names)
        rows = {row["name"]: row for row in self.profile()["companies"]}
        self.assertEqual({name for name, row in rows.items() if row["monthlyUpdatesEnabled"]}, {"Branded", "Joined"})
        self.assertEqual((rows["Branded"]["avatarUrl"], rows["Logoless"]["avatarUrl"], rows["Plain"]["avatarUrl"]),
                         ("https://img.test/new.png", "", "https://plain.synthetic.test/old.png"))
        self.assertEqual((rows["Branded"]["hasRevenue"], rows["Branded"]["shortDescription"]), ("Yes", "Kayak tours"))

    def test_more_startups_ask_no_more_questions(self):
        def asked():
            with CaptureQueriesContext(connection) as queries:
                self.profile()
                account_payload(self.ada)
            return len(queries)

        self.startup("One", monthly=[self.ada])
        self.startup("Two", shared=True)
        few = asked()
        for number in range(12):
            self.startup(f"More{number}", shared=number % 2 == 0, monthly=[self.ada], settings={BRANDING_KEY: {"avatarUrl": "x"}})
        self.assertEqual(asked(), few)
        self.assertLessEqual(few, 10)
