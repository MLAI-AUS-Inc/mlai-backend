"""The opt-in projection may read a profile, never create a binding, run or account."""

from datetime import timedelta
from types import SimpleNamespace as Obj
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from community_chat import startup_dashboard as dashboard
from community_chat.my_startup_views import ProfileView
from community_chat.startups.views import UpdatesView
from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile
from roo import cybertest_entry_views as entry


class DashboardTests(SimpleTestCase):
    def setUp(self):
        self.user = Obj(pk=21)
        self.company = VibeRaisingCompany(profile_id=4, organization_id=8)
        self.company._state.fields_cache.update(
            profile=Obj(user_id=self.user.pk),
            organization=Obj(startup_profile=Obj(reporting_timezone="Australia/Perth")),
        )

    def test_old_contract_and_opt_in_do_not_trust_url_company(self):
        request = Obj(user=self.user, query_params={"company_id": str(uuid4())})
        serializer = self.enterContext(patch("founder_tools.serializers.FounderProfileSerializer")).return_value
        serializer.data = {"companies": [{"id": str(self.company.pk)}]}
        serializer.startup_companies.return_value = [self.company]
        self.enterContext(patch("content_factory.founder_journey_cohort.account_payload", return_value={}))
        legacy = self.enterContext(patch("founder_tools.views.get_or_create_founder_profile"))
        self.assertNotIn("dashboard", ProfileView().get(request).data)
        legacy.reset_mock()
        request.query_params["dashboard"] = "1"
        self.enterContext(patch.object(dashboard, "read_profile"))
        projection = self.enterContext(patch.object(dashboard, "dashboard_payload", return_value={"version": 1}))
        self.assertEqual(ProfileView().get(request).data["dashboard"], {"version": 1})
        legacy.assert_not_called()
        projection.assert_called_once_with(self.user, [self.company], serializer.data["companies"])

    def test_first_read_does_not_create_a_profile(self):
        from core.models import User
        user = User(pk=4)
        with patch.object(VibeRaisingProfile.objects, "filter") as profiles:
            profiles.return_value.first.return_value = None
            obj = dashboard.read_profile(user)
            self.assertTrue(obj._state.adding)
            self.assertEqual(obj.user, user)
            self.assertEqual(obj.role, "founder")

    @override_settings(MY_STARTUP_TEAM_ENABLED=False)
    def test_owner_profile_uses_only_policy_and_saved_zone_pending_hides_community(self):
        admission = self.enterContext(patch.object(dashboard, "account_admission"))
        security = self.enterContext(patch.object(entry, "dashboard_security_companies", return_value={self.company.pk}))
        self.enterContext(patch.object(dashboard, "terms_out_of_date", return_value=True))
        admission.return_value = Obj(chat=False)
        result = dashboard.dashboard_payload(self.user, [self.company])
        self.assertTrue(result["termsReviewRequired"])
        self.assertFalse(result["communityAvailable"])
        self.assertEqual(result["companies"][str(self.company.pk)], {
            "securityAvailable": False, "canLeave": False, "canConfirmWebsite": True,
        })
        security.assert_not_called()
        admission.return_value = Obj(chat=True)
        result = dashboard.dashboard_payload(self.user, [self.company])
        self.assertEqual(result["companies"][str(self.company.pk)], {
            "securityAvailable": True, "canLeave": False, "canConfirmWebsite": True,
            "reportingTimezone": "Australia/Perth",
        })

    @override_settings(CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True)
    def test_provisionable_existing_revoked_and_other_creator(self):
        other = Obj(profile_id=9, profile=Obj(user_id=47), pk=uuid4())
        binding = self.enterContext(patch.object(entry.CybertestCompanyBinding, "objects"))
        self.enterContext(patch.object(entry, "_check_company_rollout"))
        general = self.enterContext(patch.object(entry, "general_access", return_value=True))
        rows = binding.filter.return_value.values_list
        rows.return_value = []
        cases = [self.company, other]
        self.assertEqual(entry.dashboard_security_companies(self.user, cases), {self.company.pk})
        general.return_value = False
        self.assertFalse(entry.dashboard_security_companies(self.user, cases))
        rows.return_value = [(self.company.pk, True, timezone.now())]
        self.assertEqual(entry.dashboard_security_companies(self.user, cases), {self.company.pk})
        general.return_value = True
        for active, verified in ((False, timezone.now()), (True, None)):
            rows.return_value = [(self.company.pk, active, verified)]
            self.assertFalse(entry.dashboard_security_companies(self.user, cases))
        binding.get_or_create.assert_not_called()

    @override_settings(CYBERTEST_PERSISTENT_BINDINGS_ENABLED=True, CYBERTEST_MEMBER_READ_ENABLED=True)
    def test_teammate_sees_security_once_there_is_a_workspace_to_read(self):
        shared, foreign = (Obj(profile_id=9, profile=Obj(user_id=47), pk=uuid4()) for _ in range(2))
        binding = self.enterContext(patch.object(entry.CybertestCompanyBinding, "objects"))
        self.enterContext(patch.object(entry, "_check_company_rollout"))
        self.enterContext(patch.object(entry, "general_access", return_value=True))
        members = self.enterContext(patch("founder_tools.membership.companies_for_user")).return_value.filter
        members.return_value.values_list.return_value = [shared.pk]
        rows = binding.filter.return_value.values_list
        rows.return_value = []
        cases = [self.company, shared, foreign]
        self.assertEqual(entry.dashboard_security_companies(self.user, cases), {self.company.pk})
        members.assert_called_once_with(pk__in=[shared.pk, foreign.pk])
        rows.return_value = [(shared.pk, True, timezone.now())]
        self.assertEqual(entry.dashboard_security_companies(self.user, cases), {self.company.pk, shared.pk})
        rows.return_value = [(shared.pk, False, timezone.now())]
        self.assertEqual(entry.dashboard_security_companies(self.user, cases), {self.company.pk})
        binding.get_or_create.assert_not_called()
        members.reset_mock()
        rows.return_value = []
        self.assertEqual(entry.dashboard_security_companies(self.user, [self.company]), {self.company.pk})
        with self.settings(CYBERTEST_MEMBER_READ_ENABLED=False):
            self.assertEqual(entry.dashboard_security_companies(self.user, cases), {self.company.pk})
        binding.filter.assert_called_with(company_id__in={self.company.pk})
        members.assert_not_called()

    @override_settings(MY_STARTUP_TEAM_ENABLED=False)
    def test_shared_pending_count_excludes_expired_inactive_and_decided_requests(self):
        self.company.membership_policy = self.company.SHARED_ACCESS
        configs = self.enterContext(patch.object(dashboard.OrganizationContentConfig.objects, "filter"))
        users = self.enterContext(patch.object(dashboard.User.objects, "filter"))
        now = timezone.now()
        requests = [
            {"request_id": str(index), "state": state, "expires_at": (now + timedelta(days=days)).isoformat(),
             "user_id": index}
            for index, (state, days) in enumerate([("pending", 3), ("pending", -1), ("approved", 5), ("pending", 2)], 1)
        ]
        configs.return_value.values_list.return_value = [(8, {"version": 1, "requests": requests})]
        users.return_value.values_list.return_value = [1]
        first = dashboard._counts(self.user, [self.company])[8]
        self.assertEqual(first["pendingRequests"], 1)
        self.assertRegex(first["pendingRequestsVersion"], r"^[0-9a-f]{64}$")
        users.assert_called_once_with(pk__in={1, 4}, is_active=True)
        configs.assert_called_once_with(organization_id__in={8})
        self.assertEqual(first, dashboard._counts(self.user, [self.company])[8])
        requests[0]["request_id"] = str(uuid4())
        second = dashboard._counts(self.user, [self.company])[8]
        self.assertEqual(first["pendingRequests"], second["pendingRequests"])
        self.assertNotEqual(first["pendingRequestsVersion"], second["pendingRequestsVersion"])

    @override_settings(MY_STARTUP_TEAM_ENABLED=True)
    def test_frozen_and_foreign_owner_have_no_actionable_count(self):
        with patch.object(dashboard.OrganizationContentConfig.objects, "filter") as config:
            for owner, frozen in [(21, True), (32, False)]:
                config.return_value.values_list.return_value = [(8, {
                    "version": 1, "owner_user_id": owner, "frozen": frozen,
                })]
                self.assertEqual(dashboard._counts(self.user, [self.company]), {})

    def test_updates_timezone_is_opt_in_only_on_the_first_page(self):
        view = UpdatesView()
        view.company = self.company
        with patch("community_chat.startups.views.MonthlyUpdateDraft.objects.filter") as drafts:
            drafts.return_value.exclude.return_value.select_related.return_value.order_by.return_value = []
            for query, expected in (({}, False), ({"dashboard": "1"}, True), ({"dashboard": "1", "offset": "50"}, False)):
                response = view.get(Obj(user=self.user, query_params=query))
                self.assertEqual(response.data.get("reportingTimezone"), "Australia/Perth" if expected else None)
                self.assertEqual(response.data["updates"], [])

    def test_invitation_only_and_frozen_claims_never_issue_a_join_reference(self):
        from founder_tools import startup_team as team
        self.enterContext(patch.object(team, "_verified", return_value=True))
        self.enterContext(patch.object(VibeRaisingCompany.objects, "filter"))
        self.enterContext(patch("founder_tools.profile_fields.visible_companies"))
        self.enterContext(patch.object(team, "_config", return_value=None))
        self.enterContext(patch.object(team.membership, "shared_workspace", return_value=self.company))
        decision = self.enterContext(patch.object(team, "_existing_join_result"))
        issue = self.enterContext(patch.object(team, "issue_join_reference", return_value="example"))
        for reason in ("invite_closed", "not_available", "not_found"):
            decision.side_effect = team.TeamError(reason, "Unavailable.")
            self.assertIsNone(team.claim_join_reference(user=self.user, organization=self.company.organization))
        issue.assert_not_called()
        decision.side_effect = None
        self.assertEqual(team.claim_join_reference(user=self.user, organization=self.company.organization), "example")

    @override_settings(MY_STARTUP_TEAM_ENABLED=False)
    def test_pulse_bootstrap_avoids_first_use_writes(self):
        from community_chat.startups import views
        self.user.community_chat_profile_id = uuid4()
        self.enterContext(patch.object(views, "FounderProfileSerializer", return_value=Obj(data={"companies": []})))
        writer = self.enterContext(patch.object(views, "get_or_create_founder_profile"))
        reader = self.enterContext(patch.object(dashboard, "read_profile"))
        data = views.BootstrapView().get(Obj(user=self.user, query_params={"dashboard": "1"})).data
        reader.assert_called_once_with(self.user)
        writer.assert_not_called()
        self.assertEqual(data["accountId"], str(self.user.community_chat_profile_id))
        # Home reads the founder journey only where the server says that the read creates nothing.
        self.assertIs(data["capabilities"]["passiveJourney"], True)

    def test_dashboard_summary_does_not_initialise_marketing_or_return_draft_text(self):
        from community_chat.my_startup_views import BootstrapView
        view = BootstrapView()
        view.company = self.company
        request = Obj(query_params={"view": "dashboard"})
        configs = self.enterContext(patch.object(dashboard.OrganizationContentConfig, "objects"))
        baseline = self.enterContext(patch("content_factory.vibe_marketing_views._latest_baseline_snapshot"))
        choices = self.enterContext(patch("content_factory.discovery_handoff.pending_selection"))
        configs.filter.return_value.first.return_value = None
        baseline.return_value = None
        self.assertIsNone(view.get(request).data["pendingTopicSelection"])
        choices.assert_not_called()
        configs.filter.return_value.first.return_value = Obj()
        baseline.return_value = Obj(domain="example.test", collected_at=timezone.now())
        choices.return_value = (Obj(run_id="r"), [{"id": "first", "text": "private"}, {"id": "second"}])
        payload = view.get(request).data
        self.assertEqual(payload["company"], {"id": str(self.company.pk)})
        self.assertEqual(payload["pendingTopicSelection"], {"runId": "r", "candidates": [{"id": "first"}]})
        self.assertFalse(payload["websiteBaseline"]["stale"])
        configs.get_or_create.assert_not_called()
        details = {"websiteRevision": 2, "publicUrl": "https://example.studio/Studio"}
        config = Obj(pillar_strategy={"startup_profile_details": details})
        configs.filter.return_value.first.return_value = config
        receipt = {"startup_website_scope": {**details, "domain": "example.studio"}}
        choices.return_value = (Obj(run_id="r", run_request=receipt), [{"id": "first"}])
        baseline.return_value = Obj(domain="example.studio", collected_at=timezone.now(), raw_payload=receipt)
        payload = view.get(request).data
        self.assertEqual(payload["websiteRevision"], 2)
        self.assertEqual(payload["pendingTopicSelection"]["runId"], "r")
        self.assertEqual(payload["websiteBaseline"]["domain"], "example.studio")
        details.update(websiteRevision=3, publicUrl="https://example.studio/Changed")
        payload = view.get(request).data
        self.assertEqual(payload["websiteRevision"], 3)
        self.assertIsNone(payload["websiteBaseline"])
        self.assertIsNone(payload["pendingTopicSelection"])

    def test_scope_must_match_even_on_same_host_with_an_older_project(self):
        from founder_tools.website_address import site_scope

        details = {"websiteRevision": 3, "publicUrl": "https://banksia.studio/Project"}
        config = Obj(pillar_strategy={"startup_profile_details": details})
        stamp = {"startup_website_scope": site_scope(config)}
        self.assertTrue(dashboard._current_site(config, stamp, baseline_domain="banksia.studio"))
        self.assertFalse(dashboard._current_site(config, stamp, baseline_domain="another.studio"))
        self.assertFalse(dashboard._current_site(config, {}))
        details["publicUrl"] = "https://banksia.studio/Other"
        self.assertFalse(dashboard._current_site(config, stamp))
        details.update(websiteRevision=5, publicUrl="https://banksia.studio/Project")
        self.assertFalse(dashboard._current_site(config, stamp))
