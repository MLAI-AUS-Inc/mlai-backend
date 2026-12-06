from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import resolve, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from content_factory.models import OrganizationContentConfig
from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStatus, ContentFactoryStepStatus
from integrations.models import ExternalServiceConnection, ExternalServiceProvider, GoogleConnection
from integrations.services.external_connectors import ConnectorOAuthError
from integrations.services.valley_harness import ValleyHarnessResult
from startup_updates.models import (
    MonthlyUpdateDraft,
    MonthlyUpdateDraftStatus,
    SlackChannelSelection,
    StartupEvent,
    StartupManualDocument,
    StartupMetricObservation,
    StartupProfile,
    UserStartupBinding,
)
from startup_updates.services import (
    DEFAULT_BACKFILL_MONTHS,
    SUPERSEDED_GMAIL_CONNECTION_ERROR,
    create_startup_update_run,
    default_startup_update_target_month,
    founder_timezone_name,
    resolve_or_create_profile,
    upsert_monthly_update_draft,
)
from .audience_visibility import monthly_update_visibility, visible_monthly_updates_for_audience
from .metric_history import build_metric_history, parse_metric_number
from .models import VibeRaisingCompany, VibeRaisingProfile


User = get_user_model()


class VibeRaisingApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="founder@example.com",
            password="password",
            first_name="Founder",
            last_name="User",
            role="participant",
        )

    def _create_founder_company(self, *, domain="acme.com", registered=True):
        profile = VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)
        organization = None
        if domain:
            organization, _ = Organization.objects.get_or_create(
                domain=domain, defaults={"name": "Acme Inc."}
            )
        # A registered company is, post-gate, a verified one — carry the ACN and
        # verification stamp so it can proceed to updates.
        company = VibeRaisingCompany.objects.create(
            profile=profile,
            name="Acme Inc.",
            organization=organization,
            domain=domain,
            registered=registered,
            abn="89000000019" if registered else None,
            acn="000000019" if registered else None,
            abr_verified_at=timezone.now() if registered else None,
            entity_type_code="PRV" if registered else "",
        )
        profile.active_company = company
        profile.save(update_fields=["active_company", "updated_at"])
        return profile, company

    def _seed_imported_revenue(self, company, *, month=date(2026, 3, 1), value="50000"):
        # An editor may retain imported revenue, but cannot create or change
        # financial evidence with a browser-supplied metric.
        startup_profile, _ = StartupProfile.objects.get_or_create(organization=company.organization)
        StartupMetricObservation.objects.create(
            organization=company.organization,
            source_provider="xero",
            metric_key="revenue",
            metric_name="Revenue",
            value_text=value,
            value_number=Decimal(value),
            unit=startup_profile.default_currency,
            period_month=month,
            confidence=1,
            source_metadata={"source_metric": "xero_profit_and_loss_revenue"},
        )

    def _create_google_connection(
        self,
        *,
        user=None,
        email="founder@gmail.com",
        refresh_token="refresh-token",
        scope="https://www.googleapis.com/auth/gmail.readonly",
    ):
        return GoogleConnection.objects.create(
            user=user or self.user,
            google_email=email,
            refresh_token=refresh_token,
            scope=scope,
        )

    def _create_manual_document(self, *, company=None, user=None, domain="acme.com", filename="memo.txt"):
        if company is None:
            _profile, company = self._create_founder_company(domain=domain, registered=True)
        organization, _startup_profile = resolve_or_create_profile(domain=domain)
        return StartupManualDocument.objects.create(
            organization=organization,
            company=company,
            created_by=user or self.user,
            original_filename=filename,
            content_type="text/plain",
            file_size_bytes=64,
            storage_path=f"vibe-raising/manual-documents/org-{organization.id}/company-{company.id}/user-{(user or self.user).id}/memo.txt",
            extraction_status="processed",
            extracted_text="Pilot conversion improved and onboarding risk remains open.",
            text_size_chars=56,
            parse_notes="text_parsed",
        )

    def _create_active_gmail_run_with_slack_selection(self):
        _profile, company = self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, startup_profile = resolve_or_create_profile(domain="acme.com")
        # Establish the tenant owner as real onboarding does. A pre-existing
        # organisation with no company owner is intentionally not claimable.
        company.organization = organization
        company.save(update_fields=["organization", "updated_at"])
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        slack_connection = ExternalServiceConnection.objects.create(
            user=self.user,
            organization=organization,
            provider=ExternalServiceProvider.SLACK,
            account_label="Acme Slack",
            access_token="xoxp-test-authority",
        )
        SlackChannelSelection.objects.create(
            connection=slack_connection,
            user=self.user,
            organization=organization,
            channel_id="C123",
            channel_name="wins",
            selected=True,
        )
        draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=default_startup_update_target_month(timezone_name=founder_timezone_name(startup_profile)),
        )
        run = create_startup_update_run(
            organization=organization,
            binding=binding,
            input_sources=["gmail"],
            update_draft=draft,
            target_month=draft.month,
        )
        run.steps.update(
            status=ContentFactoryStepStatus.COMPLETED,
            attempts=2,
            completed_at=timezone.now(),
        )
        run.status = ContentFactoryRunStatus.RUNNING
        run.current_step = "timeline_merge"
        run.save(update_fields=["status", "current_step", "updated_at"])
        return organization, binding, run

    def test_profile_requires_authentication(self):
        response = self.client.get("/api/v1/vibe-raising/profile/")
        self.assertEqual(response.status_code, 401)

    def test_get_profile_returns_404_before_onboarding(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get("/api/v1/vibe-raising/profile/")
        self.assertEqual(response.status_code, 404)

    def test_founder_profile_post_creates_profile(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.post(
            "/api/v1/vibe-raising/profile/",
            {"role": "founder"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["role"], "founder")
        self.assertIsNone(response.data["organizationName"])
        self.assertEqual(response.data["companies"], [])
        self.assertIsNone(response.data["activeCompanyId"])

        profile = VibeRaisingProfile.objects.get(user=self.user)
        self.assertEqual(profile.role, VibeRaisingProfile.ROLE_FOUNDER)
        self.assertIsNone(profile.organization_name)

    def test_investor_profile_requires_organization_name(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.post(
            "/api/v1/vibe-raising/profile/",
            {"role": "investor"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("organizationName", response.data)

    def test_profile_put_matches_post_behavior(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.put(
            "/api/v1/vibe-raising/profile/",
            {"role": "investor", "organizationName": "Alpha Ventures"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["role"], "investor")
        self.assertEqual(response.data["organizationName"], "Alpha Ventures")
        self.assertEqual(response.data["companies"], [])
        self.assertIsNone(response.data["activeCompanyId"])

    def test_founder_can_create_first_company_and_it_becomes_active(self):
        self.client.force_authenticate(user=self.user)
        VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)

        response = self.client.post(
            "/api/v1/vibe-raising/companies/",
            {
                "name": "Acme Inc.",
                "domain": "acme.com",
                "abn": "123",
                "registered": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["name"], "Acme Inc.")
        self.assertEqual(response.data["domain"], "acme.com")

        profile = VibeRaisingProfile.objects.get(user=self.user)
        self.assertIsNotNone(profile.active_company_id)
        self.assertEqual(str(profile.active_company_id), response.data["id"])

    def test_founder_can_save_company_default_audience_visibility(self):
        self.client.force_authenticate(user=self.user)
        VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)

        response = self.client.post(
            "/api/v1/vibe-raising/companies/",
            {
                "name": "Acme Inc.",
                "domain": "acme.com",
                "audienceVisibility": ["investors", "community"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["audienceVisibility"], ["community", "investors"])
        company = VibeRaisingCompany.objects.get()
        self.assertEqual(company.default_audience_visibility, ["community", "investors"])

        update_response = self.client.post(
            "/api/v1/vibe-raising/companies/",
            {
                "companyId": str(company.id),
                "name": "Acme Inc.",
                "domain": "acme.com",
                "audienceVisibility": "investor",
            },
            format="json",
        )

        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(update_response.data["audienceVisibility"], ["investors"])
        company.refresh_from_db()
        self.assertEqual(company.default_audience_visibility, ["investors"])

    def test_company_default_audience_visibility_accepts_all_valid_combinations(self):
        self.client.force_authenticate(user=self.user)
        VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)

        cases = [
            (["just_me"], ["just_me"]),
            (["community"], ["community"]),
            (["investors"], ["investors"]),
            (["investors", "community"], ["community", "investors"]),
        ]
        for index, (audience_visibility, expected) in enumerate(cases):
            with self.subTest(audience_visibility=audience_visibility):
                response = self.client.post(
                    "/api/v1/vibe-raising/companies/",
                    {
                        "name": f"Company {index}",
                        "domain": f"company-{index}.example",
                        "audienceVisibility": audience_visibility,
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["audienceVisibility"], expected)
                company = VibeRaisingCompany.objects.get(name=f"Company {index}")
                self.assertEqual(company.default_audience_visibility, expected)

    def test_company_default_audience_visibility_rejects_invalid_combo(self):
        self.client.force_authenticate(user=self.user)
        VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)

        invalid_combinations = [
            ["just_me", "community"],
            ["just_me", "investors"],
            ["just_me", "community", "investors"],
        ]
        for index, audience_visibility in enumerate(invalid_combinations):
            with self.subTest(audience_visibility=audience_visibility):
                response = self.client.post(
                    "/api/v1/vibe-raising/companies/",
                    {
                        "name": f"Acme {index}",
                        "domain": f"acme-{index}.com",
                        "audienceVisibility": audience_visibility,
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, 400)
        self.assertEqual(VibeRaisingCompany.objects.count(), 0)

    def test_founder_can_update_owned_company_by_company_id(self):
        self.client.force_authenticate(user=self.user)
        profile = VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)
        company = VibeRaisingCompany.objects.create(
            profile=profile,
            name="Acme Inc.",
            domain="old.example",
            registered=False,
        )

        abr = lambda abn: {
            "configured": True,
            "reachable": True,
            "found": True,
            "active": True,
            "abn": abn,
            "is_company": True,
            "acn": "000000019",
            "entity_type_code": "PRV",
        }
        with patch("content_factory.vibe_marketing_views.verify_company_with_abr", side_effect=abr):
            response = self.client.post(
                "/api/v1/vibe-raising/companies/",
                {
                    "companyId": str(company.id),
                    "name": "Acme Inc.",
                    "domain": "new.example",
                    "abn": "89000000019",
                    "registered": True,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        company.refresh_from_db()
        self.assertEqual(company.domain, "new.example")
        self.assertTrue(company.registered)
        self.assertEqual(company.acn, "000000019")

    def test_retry_create_same_name_does_not_duplicate_company(self):
        self.client.force_authenticate(user=self.user)
        VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)

        first = self.client.post(
            "/api/v1/vibe-raising/companies/",
            {"name": "Acme Inc.", "domain": "first.example"},
            format="json",
        )
        second = self.client.post(
            "/api/v1/vibe-raising/companies/",
            {"name": "acme inc.", "domain": "second.example"},
            format="json",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(VibeRaisingCompany.objects.count(), 1)

        company = VibeRaisingCompany.objects.get()
        self.assertEqual(company.domain, "second.example")

    def test_founder_can_save_monthly_update_for_active_company(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        self._seed_imported_revenue(company)

        response = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {
                "month": "March",
                "year": 2026,
                "highlights": "Closed two pilots\nHired first AE",
                "challenges": "Longer sales cycle",
                "asks": "Intros to health system buyers",
                "learnings": "Founder-led demos convert better with clinical operators",
                "next30Days": "Close the hospital pilot and finish onboarding analytics",
                "summary": "Strong month with enterprise momentum.",
                "sourceUrl": "https://example.com/march-update",
                "videoUrl": "https://storage.example.com/vibe-raising/demo.mp4",
                "videoStoragePath": "vibe-raising/update-videos/org-1/user-1/demo.mp4",
                "videoContentType": "video/mp4",
                "videoFileSizeBytes": 12345,
                "videoOriginalFilename": "demo.mp4",
                "metrics": {
                    "revenue": "50000",
                    "activeUsers": "3420",
                    "websiteVisitors": "1200",
                    "ignored": "noop",
                },
                "metricSuggestions": [
                    {"metricKey": "customerInterviews", "label": "Customer Interviews", "reason": "Track discovery."},
                    {"metricKey": "ignoredMetric", "label": "Ignored Metric", "reason": "Not curated."},
                ],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        draft = MonthlyUpdateDraft.objects.get(organization__domain="acme.com", month=date(2026, 3, 1))
        self.assertEqual(draft.status, MonthlyUpdateDraftStatus.DRAFT)
        self.assertIsNone(draft.published_at)
        self.assertEqual(draft.audience_visibility, ["just_me"])
        self.assertEqual(draft.structured_memo["highlights"], ["Closed two pilots", "Hired first AE"])
        self.assertEqual(draft.structured_memo["lowlights"], ["Longer sales cycle"])
        self.assertEqual(draft.structured_memo["asks"], ["Intros to health system buyers"])
        self.assertEqual(draft.structured_memo["learnings"], ["Founder-led demos convert better with clinical operators"])
        self.assertEqual(draft.structured_memo["next_30_days"], ["Close the hospital pilot and finish onboarding analytics"])
        self.assertEqual(draft.structured_memo["summary"], "Strong month with enterprise momentum.")
        self.assertEqual(draft.structured_memo["source_url"], "https://example.com/march-update")
        self.assertEqual(draft.structured_memo["video_url"], "https://storage.example.com/vibe-raising/demo.mp4")
        self.assertEqual(draft.structured_memo["video"]["content_type"], "video/mp4")
        self.assertEqual(draft.structured_memo["video"]["file_size_bytes"], 12345)
        self.assertEqual(
            draft.structured_memo["metric_suggestions"],
            [{"metric_key": "customerInterviews", "label": "Customer Interviews", "reason": "Track discovery."}],
        )
        self.assertEqual(response.data["update"]["month"], "March 2026")
        self.assertEqual(response.data["update"]["visibility"], "private")
        self.assertEqual(response.data["update"]["audienceVisibility"], ["just_me"])
        self.assertIsNone(response.data["update"]["publishedAt"])
        self.assertEqual(response.data["update"]["summary"], "Strong month with enterprise momentum.")
        self.assertEqual(response.data["update"]["sourceUrl"], "https://example.com/march-update")
        self.assertEqual(response.data["update"]["videoUrl"], "https://storage.example.com/vibe-raising/demo.mp4")
        self.assertEqual(response.data["update"]["videoContentType"], "video/mp4")
        self.assertEqual(response.data["update"]["videoOriginalFilename"], "demo.mp4")
        self.assertEqual(response.data["update"]["learnings"], "Founder-led demos convert better with clinical operators")
        self.assertEqual(response.data["update"]["next30Days"], "Close the hospital pilot and finish onboarding analytics")
        self.assertEqual(response.data["update"]["metrics"]["revenue"], "50000")
        self.assertEqual(response.data["update"]["metrics"]["websiteVisitors"], "1200")
        self.assertEqual(
            response.data["update"]["metricSuggestions"],
            [{"metricKey": "customerInterviews", "label": "Customer Interviews", "reason": "Track discovery."}],
        )
        self.assertEqual(response.data["update"]["metrics"]["ignored"], "noop")
        self.assertEqual(response.data["update"]["id"], draft.id)
        self.assertIsInstance(response.data["update"]["id"], int)

    def test_monthly_update_defaults_to_company_visibility_for_new_updates_only(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        company.default_audience_visibility = ["community"]
        company.save(update_fields=["default_audience_visibility", "updated_at"])

        first = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {"month": "March", "year": 2026, "highlights": "Closed two pilots"},
            format="json",
        )
        self.assertEqual(first.status_code, 201)
        march = MonthlyUpdateDraft.objects.get(organization__domain="acme.com", month=date(2026, 3, 1))
        self.assertEqual(march.current_revision.structured_memo["_audience_visibility"], ["community"])

        company.default_audience_visibility = ["investors"]
        company.save(update_fields=["default_audience_visibility", "updated_at"])
        edit_existing = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {"month": "March", "year": 2026, "highlights": "Edited March", "expectedRevision": march.current_revision_id},
            format="json",
        )
        self.assertEqual(edit_existing.status_code, 200)
        march.refresh_from_db()
        self.assertEqual(march.current_revision.structured_memo["_audience_visibility"], ["community"])

        future = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {"month": "April", "year": 2026, "highlights": "Started April"},
            format="json",
        )
        self.assertEqual(future.status_code, 201)
        april = MonthlyUpdateDraft.objects.get(organization__domain="acme.com", month=date(2026, 4, 1))
        self.assertEqual(april.current_revision.structured_memo["_audience_visibility"], ["just_me"])

    def test_monthly_update_accepts_allowed_audience_visibility_combinations(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        cases = [
            ("January", 1, ["just_me"]),
            ("February", 2, ["community"]),
            ("March", 3, ["investors"]),
            ("April", 4, ["investors", "community"]),
        ]
        for month_name, month_number, audience_visibility in cases:
            with self.subTest(audience_visibility=audience_visibility):
                response = self.client.post(
                    "/api/v1/vibe-raising/updates/",
                    {
                        "month": month_name,
                        "year": 2026,
                        "highlights": f"{month_name} highlight",
                        "audienceVisibility": audience_visibility,
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, 201)
                self.assertEqual(
                    response.data["update"]["audienceVisibility"],
                    ["community"] if "community" in audience_visibility else ["just_me"],
                )
                draft = MonthlyUpdateDraft.objects.get(
                    organization__domain="acme.com",
                    month=date(2026, month_number, 1),
                )
                self.assertEqual(draft.current_revision.structured_memo["_audience_visibility"], response.data["update"]["audienceVisibility"])

    def test_monthly_update_rejects_invalid_audience_visibility_combo(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        invalid_combinations = [
            ("March", ["just_me", "community"]),
            ("April", ["just_me", "investors"]),
            ("May", ["just_me", "community", "investors"]),
        ]
        for month_name, audience_visibility in invalid_combinations:
            with self.subTest(audience_visibility=audience_visibility):
                response = self.client.post(
                    "/api/v1/vibe-raising/updates/",
                    {
                        "month": month_name,
                        "year": 2026,
                        "highlights": "Closed two pilots",
                        "audienceVisibility": audience_visibility,
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, 400)
        self.assertFalse(MonthlyUpdateDraft.objects.filter(organization__domain="acme.com").exists())

    @patch("startup_updates.rewards.award_completion", return_value={"points": 5, "awarded": True, "status": "awarded"})
    def test_draft_publish_preserves_audience_visibility(self, mock_award):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {
                "month": "June",
                "year": 2026,
                "highlights": "Prepared investor and community update",
                "audienceVisibility": ["investors", "community"],
                "saveMode": "draft",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        draft = MonthlyUpdateDraft.objects.get(organization__domain="acme.com", month=date(2026, 6, 1))
        self.assertEqual(draft.status, MonthlyUpdateDraftStatus.DRAFT)
        self.assertIsNone(draft.published_at)
        self.assertEqual(draft.current_revision.structured_memo["_audience_visibility"], ["community"])
        self.assertEqual(response.data["update"]["visibility"], "private")

        updates_response = self.client.get("/api/v1/vibe-raising/updates/")
        self.assertEqual(updates_response.status_code, 200)
        self.assertEqual(updates_response.data["updates"], [])
        drafts_response = self.client.get("/api/v1/vibe-raising/drafts/")
        self.assertEqual(drafts_response.status_code, 200)
        self.assertEqual(len(drafts_response.data["drafts"]), 1)
        self.assertEqual(drafts_response.data["drafts"][0]["audienceVisibility"], ["community"])

        publish_response = self.client.post(f"/api/v1/vibe-raising/updates/{draft.id}/publish/", {"companyId": company.pk, "revisionId": response.data["update"]["revisionId"], "revisionHash": response.data["update"]["revisionHash"], "audienceVisibility": ["community"]}, format="json")

        self.assertEqual(publish_response.status_code, 200)
        self.assertEqual(publish_response.data["update"]["visibility"], "published")
        self.assertEqual(publish_response.data["update"]["audienceVisibility"], ["community"])
        self.assertIsNotNone(publish_response.data["update"]["publishedAt"])
        draft.refresh_from_db()
        self.assertEqual(draft.status, MonthlyUpdateDraftStatus.READY)
        self.assertIsNotNone(draft.published_at)
        self.assertEqual(draft.audience_visibility, ["community"])
        self.assertEqual(self.client.get("/api/v1/vibe-raising/drafts/").data["drafts"], [])
        mock_award.assert_called_once_with(self.user, company, draft, newly_approved=True)

    def test_publish_requires_founder_owner(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        company.organization = organization
        company.save(update_fields=["organization", "updated_at"])
        draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 6, 1),
            status=MonthlyUpdateDraftStatus.DRAFT,
            audience_visibility=["investors"],
        )
        url = f"/api/v1/vibe-raising/updates/{draft.id}/publish/"

        anonymous_response = APIClient().post(url)

        investor = User.objects.create_user(email="investor@example.com", password="password")
        VibeRaisingProfile.objects.create(user=investor, role=VibeRaisingProfile.ROLE_INVESTOR)
        self.client.force_authenticate(user=investor)
        investor_response = self.client.post(url)

        other_user = User.objects.create_user(email="other-founder@example.com", password="password")
        other_profile = VibeRaisingProfile.objects.create(user=other_user, role=VibeRaisingProfile.ROLE_FOUNDER)
        other_company = VibeRaisingCompany.objects.create(
            profile=other_profile,
            name="Other Acme",
            domain="acme.com",
            registered=True,
        )
        other_profile.active_company = other_company
        other_profile.save(update_fields=["active_company", "updated_at"])
        self.client.force_authenticate(user=other_user)
        non_owner_response = self.client.post(url)

        self.assertEqual(anonymous_response.status_code, 401)
        self.assertEqual(investor_response.status_code, 403)
        self.assertEqual(non_owner_response.status_code, 409)
        draft.refresh_from_db()
        self.assertIsNone(draft.published_at)
        self.assertEqual(draft.status, MonthlyUpdateDraftStatus.DRAFT)

    @patch("startup_updates.rewards.award_completion", return_value={"points": 5, "awarded": True, "status": "awarded"})
    def test_publish_is_idempotent_and_preserves_existing_visibility(self, mock_award):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        company.organization = organization
        company.save(update_fields=["organization", "updated_at"])
        draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 6, 1),
            status=MonthlyUpdateDraftStatus.DRAFT,
            audience_visibility=["investors"],
        )
        url = f"/api/v1/vibe-raising/updates/{draft.id}/publish/"

        saved = self.client.post("/api/v1/vibe-raising/updates/", {"companyId": company.pk, "month": "June", "year": 2026, "saveMode": "draft", "highlights": "Reviewed update", "audienceVisibility": ["just_me"]}, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        receipt = {"companyId": company.pk, "revisionId": saved.data["update"]["revisionId"], "revisionHash": saved.data["update"]["revisionHash"], "audienceVisibility": ["just_me"]}
        first_response = self.client.post(url, receipt, format="json")
        draft.refresh_from_db()
        first_published_at = draft.published_at
        second_response = self.client.post(url, receipt, format="json")
        draft.refresh_from_db()

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertIsNotNone(first_published_at)
        self.assertEqual(draft.published_at, first_published_at)
        self.assertEqual(draft.audience_visibility, ["just_me"])
        self.assertEqual(second_response.data["update"]["audienceVisibility"], ["just_me"])
        self.assertEqual(mock_award.call_count, 2)
        self.assertFalse(mock_award.call_args.kwargs["newly_approved"])

    def test_editing_published_update_preserves_publish_state_and_visibility_when_omitted(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        company.organization = organization
        company.save(update_fields=["organization", "updated_at"])
        published_at = timezone.now()
        draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 6, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["community"],
            published_at=published_at,
            structured_memo={"highlights": ["Initial highlight"]},
        )

        response = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {
                "month": "June",
                "year": 2026,
                "highlights": "Edited highlight",
                "saveMode": "draft",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        draft.refresh_from_db()
        self.assertEqual(draft.status, MonthlyUpdateDraftStatus.DRAFT)
        self.assertEqual(draft.published_at, published_at)
        self.assertEqual(draft.audience_visibility, ["community"])
        self.assertEqual(draft.structured_memo["highlights"], ["Edited highlight"])
        self.assertEqual(response.data["update"]["visibility"], "private")
        self.assertEqual(response.data["update"]["audienceVisibility"], ["community"])

        self.assertEqual(draft.published_revision.structured_memo["highlights"], ["Initial highlight"])
        public_copy = self.client.get("/api/v1/vibe-raising/updates/").data["updates"][0]
        self.assertEqual(public_copy["highlights"], "Initial highlight")
        self.assertEqual(public_copy["evidenceStatus"], "legacy_unverified")

    def test_drafts_endpoint_returns_only_unpublished_owner_rows(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        company.organization = organization
        company.save(update_fields=["organization", "updated_at"])
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 1, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["community"],
            published_at=timezone.now(),
        )
        owner_draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 2, 1),
            status=MonthlyUpdateDraftStatus.DRAFT,
            audience_visibility=["community"],
        )
        owner_ready_unpublished = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 3, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["investors"],
        )
        other_user = User.objects.create_user(email="other@example.com", password="password")
        other_profile = VibeRaisingProfile.objects.create(user=other_user, role=VibeRaisingProfile.ROLE_FOUNDER)
        other_organization = Organization.objects.create(name="Other Co", domain="other.example")
        VibeRaisingCompany.objects.create(
            profile=other_profile,
            organization=other_organization,
            name="Other Co",
            domain="other.example",
        )
        MonthlyUpdateDraft.objects.create(
            organization=other_organization,
            month=date(2026, 4, 1),
            status=MonthlyUpdateDraftStatus.DRAFT,
            audience_visibility=["community"],
        )

        response = self.client.get("/api/v1/vibe-raising/drafts/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {int(item["id"]) for item in response.data["drafts"]},
            {owner_draft.id, owner_ready_unpublished.id},
        )

    def test_audience_visibility_filters_published_community_and_investor_surfaces(self):
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        now = timezone.now()
        community = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 1, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["community"],
            published_at=now,
        )
        investors = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 2, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["investors"],
            published_at=now,
        )
        both = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 3, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["community", "investors"],
            published_at=now,
        )
        private = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 4, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["just_me"],
            published_at=now,
        )
        draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 5, 1),
            status=MonthlyUpdateDraftStatus.DRAFT,
            audience_visibility=["community", "investors"],
        )

        community_ids = set(
            visible_monthly_updates_for_audience(MonthlyUpdateDraft.objects.all(), "community").values_list("id", flat=True)
        )
        investor_ids = set(
            visible_monthly_updates_for_audience(MonthlyUpdateDraft.objects.all(), "investor").values_list("id", flat=True)
        )
        queryset_investor_ids = set(
            MonthlyUpdateDraft.objects.visible_to_audience("investor").values_list("id", flat=True)
        )

        self.assertEqual(community_ids, {community.id, both.id})
        self.assertEqual(investor_ids, {investors.id, both.id})
        self.assertEqual(queryset_investor_ids, {investors.id, both.id})
        self.assertNotIn(private.id, community_ids | investor_ids)
        self.assertNotIn(draft.id, community_ids | investor_ids)

    def test_monthly_updates_get_filters_audience_query_for_founder_preview(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        now = timezone.now()
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 1, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["community"],
            published_at=now,
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 2, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["investors"],
            published_at=now,
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 3, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["community", "investors"],
            published_at=now,
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 4, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["just_me"],
            published_at=now,
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 5, 1),
            status=MonthlyUpdateDraftStatus.DRAFT,
            audience_visibility=["community", "investors"],
        )

        founder_response = self.client.get("/api/v1/vibe-raising/updates/?audience=founder")
        community_response = self.client.get("/api/v1/vibe-raising/updates/?audience=community")
        investor_response = self.client.get("/api/v1/vibe-raising/updates/?audience=investor")
        invalid_response = self.client.get("/api/v1/vibe-raising/updates/?audience=just_me")

        self.assertEqual(founder_response.status_code, 200)
        self.assertEqual(len(founder_response.data["updates"]), 4)
        self.assertEqual(community_response.status_code, 200)
        self.assertEqual(
            [update["isoMonth"] for update in community_response.data["updates"]],
            ["2026-03-01", "2026-01-01"],
        )
        self.assertEqual(investor_response.status_code, 200)
        self.assertEqual(
            [update["isoMonth"] for update in investor_response.data["updates"]],
            ["2026-03-01", "2026-02-01"],
        )
        self.assertEqual(invalid_response.status_code, 400)

    def test_startup_update_draft_payloads_include_visibility_fields(self):
        from startup_updates.api_views import _serialize_draft
        from startup_updates.serializers import DraftResultsSerializer

        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        published_at = timezone.now()
        draft = MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 7, 1),
            status=MonthlyUpdateDraftStatus.READY,
            audience_visibility=["community", "investors"],
            published_at=published_at,
        )

        serialized = _serialize_draft(draft)

        self.assertEqual(serialized["audience_visibility"], ["community", "investors"])
        self.assertEqual(serialized["audienceVisibility"], ["community", "investors"])
        self.assertEqual(serialized["published_at"], published_at.isoformat())
        self.assertEqual(serialized["publishedAt"], published_at.isoformat())

        legacy_draft = MonthlyUpdateDraft(audience_visibility=None)
        self.assertEqual(monthly_update_visibility(legacy_draft), ["just_me"])

        serializer = DraftResultsSerializer(
            data={
                "drafts": [
                    {
                        "month": "2026-08-01",
                        "snapshot_id": 1,
                        "structured_memo": {"highlights": ["Generated highlight"]},
                        "audienceVisibility": ["investor"],
                    }
                ]
            }
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["drafts"][0]["audience_visibility"], ["investors"])

    @patch("vibe_raising.views.upload_file_to_storage")
    def test_founder_can_upload_update_video(self, mock_upload):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        mock_upload.return_value = "https://storage.example.com/vibe-raising/demo.mp4"

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/",
            {"video": SimpleUploadedFile("demo.mp4", b"video-bytes", content_type="video/mp4")},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["videoUrl"], mock_upload.return_value)
        self.assertEqual(response.data["contentType"], "video/mp4")
        self.assertEqual(response.data["fileSizeBytes"], len(b"video-bytes"))
        self.assertEqual(response.data["originalFilename"], "demo.mp4")
        self.assertTrue(response.data["storagePath"].startswith("vibe-raising/update-videos/org-"))
        mock_upload.assert_called_once()

    @patch("vibe_raising.views.upload_file_to_storage")
    def test_founder_video_upload_accepts_common_formats_and_extension_fallbacks(self, mock_upload):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        mock_upload.return_value = "https://storage.example.com/vibe-raising/demo-video"

        cases = [
            ("demo.mov", "video/quicktime", "video/quicktime"),
            ("demo.webm", "video/webm", "video/webm"),
            ("demo.mkv", "application/octet-stream", "video/x-matroska"),
            ("demo.avi", "", "video/x-msvideo"),
        ]
        for filename, content_type, expected_content_type in cases:
            with self.subTest(filename=filename):
                response = self.client.post(
                    "/api/v1/vibe-raising/uploads/video/",
                    {
                        "video": SimpleUploadedFile(
                            filename,
                            b"video-bytes",
                            content_type=content_type,
                        )
                    },
                    format="multipart",
                )

                self.assertEqual(response.status_code, 201)
                self.assertEqual(response.data["contentType"], expected_content_type)

        self.assertEqual(mock_upload.call_count, len(cases))

    @patch("vibe_raising.views.create_signed_upload_url")
    def test_founder_can_create_signed_video_upload_session(self, mock_signed_url):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        mock_signed_url.return_value = "https://storage-upload.example.com/signed-put"

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/session/",
            {
                "originalFilename": "demo.mp4",
                "contentType": "video/mp4",
                "fileSizeBytes": 12345,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["uploadUrl"], mock_signed_url.return_value)
        self.assertEqual(response.data["contentType"], "video/mp4")
        self.assertEqual(response.data["fileSizeBytes"], 12345)
        self.assertEqual(response.data["maxUploadBytes"], 250 * 1024 * 1024)
        self.assertEqual(response.data["requiredHeaders"]["Content-Type"], "video/mp4")
        self.assertTrue(response.data["storagePath"].startswith("vibe-raising/update-videos/org-"))
        mock_signed_url.assert_called_once()

    @patch("vibe_raising.views.create_signed_upload_url")
    def test_signed_video_upload_session_accepts_common_formats_and_extension_fallbacks(self, mock_signed_url):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        mock_signed_url.return_value = "https://storage-upload.example.com/signed-put"

        cases = [
            ("demo.mov", "video/quicktime", "video/quicktime"),
            ("demo.webm", "video/webm", "video/webm"),
            ("demo.mkv", "application/octet-stream", "video/x-matroska"),
            ("demo.avi", "", "video/x-msvideo"),
        ]
        for filename, content_type, expected_content_type in cases:
            with self.subTest(filename=filename):
                response = self.client.post(
                    "/api/v1/vibe-raising/uploads/video/session/",
                    {
                        "originalFilename": filename,
                        "contentType": content_type,
                        "fileSizeBytes": 12345,
                    },
                    format="json",
                )

                self.assertEqual(response.status_code, 201)
                self.assertEqual(response.data["contentType"], expected_content_type)

        self.assertEqual(mock_signed_url.call_count, len(cases))

    def test_signed_video_upload_session_rejects_non_video_content(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/session/",
            {
                "originalFilename": "notes.txt",
                "contentType": "text/plain",
                "fileSizeBytes": 12345,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Uploaded file must be a supported video.")

    def test_signed_video_upload_session_rejects_unsupported_video_format(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/session/",
            {
                "originalFilename": "legacy.flv",
                "contentType": "video/x-flv",
                "fileSizeBytes": 12345,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Uploaded file must be a supported video.")

    @patch("vibe_raising.views.create_signed_upload_url")
    def test_founder_can_create_signed_manual_document_upload_session(self, mock_signed_url):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        mock_signed_url.return_value = "https://storage-upload.example.com/signed-put"

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/manual-documents/session/",
            {
                "originalFilename": "memo.pdf",
                "contentType": "application/pdf",
                "fileSizeBytes": 12345,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["uploadUrl"], mock_signed_url.return_value)
        self.assertEqual(response.data["contentType"], "application/pdf")
        self.assertEqual(response.data["fileSizeBytes"], 12345)
        self.assertEqual(response.data["maxUploadBytes"], 25 * 1024 * 1024)
        self.assertEqual(response.data["requiredHeaders"]["Content-Type"], "application/pdf")
        self.assertTrue(response.data["storagePath"].startswith("vibe-raising/manual-documents/org-"))
        self.assertIn("/user-", response.data["storagePath"])

    def test_signed_manual_document_upload_session_rejects_unsupported_documents(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/manual-documents/session/",
            {
                "originalFilename": "logo.png",
                "contentType": "image/png",
                "fileSizeBytes": 12345,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Uploaded file must be a supported document.")

    @patch("vibe_raising.views.download_storage_object_bytes")
    @patch("vibe_raising.views.finalize_private_uploaded_storage_object")
    @patch("vibe_raising.views.create_signed_upload_url")
    def test_founder_can_complete_manual_document_upload(self, mock_signed_url, mock_finalize, mock_download):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        mock_signed_url.return_value = "https://storage-upload.example.com/signed-put"

        session_response = self.client.post(
            "/api/v1/vibe-raising/uploads/manual-documents/session/",
            {
                "originalFilename": "memo.txt",
                "contentType": "text/plain",
                "fileSizeBytes": 33,
            },
            format="json",
        )
        storage_path = session_response.data["storagePath"]
        mock_finalize.return_value = {"contentType": "text/plain", "fileSizeBytes": 33, "updated": None}
        mock_download.return_value = b"Closed two pilots and reduced churn."

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/manual-documents/complete/",
            {
                "storagePath": storage_path,
                "originalFilename": "memo.txt",
                "contentType": "text/plain",
                "fileSizeBytes": 33,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["document"]["originalFilename"], "memo.txt")
        self.assertEqual(response.data["document"]["extractionStatus"], "processed")
        self.assertNotIn("storagePath", response.data["document"])
        document = StartupManualDocument.objects.get(id=response.data["document"]["id"])
        self.assertEqual(document.extracted_text, "Closed two pilots and reduced churn.")
        self.assertEqual(document.storage_path, storage_path)

    @patch("vibe_raising.views.finalize_private_uploaded_storage_object")
    def test_manual_document_complete_rejects_wrong_storage_prefix(self, mock_finalize):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/manual-documents/complete/",
            {
                "storagePath": "vibe-raising/manual-documents/org-999/company-other/user-999/memo.txt",
                "originalFilename": "memo.txt",
                "contentType": "text/plain",
                "fileSizeBytes": 10,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Invalid upload path.")
        mock_finalize.assert_not_called()

    @patch("vibe_raising.views.create_signed_read_url")
    def test_manual_document_list_download_and_delete_are_owner_scoped(self, mock_read_url):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        document = self._create_manual_document(company=company)
        mock_read_url.return_value = "https://storage.example.com/read"

        list_response = self.client.get("/api/v1/vibe-raising/uploads/manual-documents/")
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.data["documents"][0]["id"], str(document.id))
        self.assertNotIn("storagePath", list_response.data["documents"][0])

        download_response = self.client.get(f"/api/v1/vibe-raising/uploads/manual-documents/{document.id}/download/")
        self.assertEqual(download_response.status_code, 200)
        self.assertEqual(download_response.data["downloadUrl"], mock_read_url.return_value)

        other_user = User.objects.create_user(email="other@example.com", password="password", role="participant")
        other_profile = VibeRaisingProfile.objects.create(user=other_user, role=VibeRaisingProfile.ROLE_FOUNDER)
        other_company = VibeRaisingCompany.objects.create(
            profile=other_profile,
            name="Other Co",
            domain="acme.com",
            registered=True,
        )
        other_profile.active_company = other_company
        other_profile.save(update_fields=["active_company", "updated_at"])
        self.client.force_authenticate(user=other_user)
        denied_response = self.client.get(f"/api/v1/vibe-raising/uploads/manual-documents/{document.id}/download/")
        self.assertEqual(denied_response.status_code, 409)
        self.assertIn("domain", str(denied_response.data).lower())

        admin_user = User.objects.create_superuser(email="admin@example.com", password="password")
        self.client.force_authenticate(user=admin_user)
        admin_response = self.client.get(f"/api/v1/vibe-raising/uploads/manual-documents/{document.id}/download/")
        self.assertEqual(admin_response.status_code, 200)

        self.client.force_authenticate(user=self.user)
        with patch("vibe_raising.views.delete_storage_object") as mock_delete:
            delete_response = self.client.delete(f"/api/v1/vibe-raising/uploads/manual-documents/{document.id}/")
        self.assertEqual(delete_response.status_code, 204)
        mock_delete.assert_called_once_with(document.storage_path)
        self.assertFalse(StartupManualDocument.objects.filter(id=document.id).exists())

    @patch("vibe_raising.views.notify_valley_run_created")
    def test_email_draft_start_accepts_manual_documents_without_gmail(self, mock_notify):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        document = self._create_manual_document(company=company)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {
                    "inputSources": ["manual_documents"],
                    "manualDocumentIds": [str(document.id)],
                    "manualSummary": "Founder-added investor memo.",
                    "targetMonth": "2026-03-01",
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(run.run_request["input_sources"], ["manual_documents"])
        self.assertIsNone(run.run_request["google_connection_id"])
        self.assertEqual(run.run_request["manual_document_ids"], [str(document.id)])
        self.assertEqual(run.run_request["manual_summary"], "Founder-added investor memo.")
        self.assertNotIn("external_context", run.run_request)
        self.assertEqual(run.run_request["source_preflight_version"], 1)
        self.assertFalse(run.run_request.get("source_preflight_complete", False))
        mock_notify.assert_called_once_with(run.run_id)

    @patch("vibe_raising.views.notify_valley_run_created")
    def test_email_draft_start_preserves_gmail_for_complete_source_checks(self, mock_notify):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        document = self._create_manual_document(company=company)
        self._create_google_connection(scope="openid https://www.googleapis.com/auth/userinfo.email")
        organization, _startup_profile = resolve_or_create_profile(domain="acme.com")
        ExternalServiceConnection.objects.create(
            user=self.user,
            organization=organization,
            provider=ExternalServiceProvider.XERO,
            account_label="Acme Xero",
            status="connected",
            last_synced_at=timezone.now(),
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {
                    "inputSources": ["gmail", "xero", "manual_documents"],
                    "manualDocumentIds": [str(document.id)],
                    "targetMonth": "2026-03-01",
                },
                format="json",
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["state"], "queued")
        self.assertTrue(response.data["gmailConnected"])
        self.assertFalse(response.data["hasGmailScope"])
        self.assertTrue(response.data["needsGmailReconnect"])
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(run.run_request["input_sources"], ["gmail", "xero", "manual_documents"])
        self.assertIsNotNone(run.run_request["google_connection_id"])
        self.assertNotIn("external_context", run.run_request)
        self.assertEqual(run.run_request["source_preflight_version"], 1)
        mock_notify.assert_called_once_with(run.run_id)

    @patch("vibe_raising.views.notify_valley_run_created")
    def test_email_draft_start_defers_missing_gmail_scope_to_source_checks(self, notify):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        self._create_google_connection(scope="openid https://www.googleapis.com/auth/userinfo.email")
        response = self.client.post("/api/v1/vibe-raising/email-draft/start/",
            {"inputSources": ["gmail"], "targetMonth": "2026-03-01"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["state"], "queued")
        self.assertTrue(response.data["gmailConnected"])
        self.assertFalse(response.data["hasGmailScope"])
        self.assertTrue(response.data["needsGmailReconnect"])
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(run.run_request["input_sources"], ["gmail"])
        self.assertEqual(run.run_request["source_preflight_version"], 1)
        notify.assert_called_once_with(run.run_id)


    @patch("vibe_raising.views.MAX_VIBE_RAISING_VIDEO_SIZE_BYTES", 1024)
    def test_signed_video_upload_session_rejects_oversized_video(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/session/",
            {
                "originalFilename": "oversized.mp4",
                "contentType": "video/mp4",
                "fileSizeBytes": 1025,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("maximum size", response.data["detail"])

    @patch("vibe_raising.views.finalize_uploaded_storage_object")
    def test_founder_can_complete_signed_video_upload(self, mock_finalize):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        organization, _startup_profile = resolve_or_create_profile(domain=company.domain)
        storage_path = f"vibe-raising/update-videos/org-{organization.id}/user-{self.user.id}/demo.mp4"
        mock_finalize.return_value = {
            "url": "https://storage.example.com/vibe-raising/demo.mp4",
            "contentType": "video/mp4",
            "fileSizeBytes": 12345,
        }

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/complete/",
            {
                "storagePath": storage_path,
                "originalFilename": "demo.mp4",
                "contentType": "video/mp4",
                "fileSizeBytes": 12345,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["videoUrl"], mock_finalize.return_value["url"])
        self.assertEqual(response.data["storagePath"], storage_path)
        self.assertEqual(response.data["contentType"], "video/mp4")
        self.assertEqual(response.data["fileSizeBytes"], 12345)
        self.assertEqual(response.data["originalFilename"], "demo.mp4")
        mock_finalize.assert_called_once_with(storage_path, content_type="video/mp4")

    @patch("vibe_raising.views.finalize_uploaded_storage_object")
    def test_complete_signed_video_upload_rejects_wrong_storage_path(self, mock_finalize):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/complete/",
            {
                "storagePath": "vibe-raising/update-videos/org-999/user-999/demo.mp4",
                "originalFilename": "demo.mp4",
                "contentType": "video/mp4",
                "fileSizeBytes": 12345,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Invalid upload path.")
        mock_finalize.assert_not_called()

    def test_founder_video_upload_rejects_non_video_content(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/",
            {"video": SimpleUploadedFile("notes.txt", b"plain-text", content_type="text/plain")},
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Uploaded file must be a supported video.")

    @patch("vibe_raising.views.MAX_VIBE_RAISING_VIDEO_SIZE_BYTES", 1024)
    def test_founder_video_upload_rejects_oversized_video(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)

        response = self.client.post(
            "/api/v1/vibe-raising/uploads/video/",
            {
                "video": SimpleUploadedFile(
                    "oversized.mp4",
                    b"a" * 1025,
                    content_type="video/mp4",
                )
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("maximum size", response.data["detail"])

    def test_founder_can_list_monthly_updates_for_active_company(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 2, 1),
            status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
            structured_memo={
                "highlights": ["Closed a channel partnership", "Shipped onboarding refresh"],
                "lowlights": ["Sales cycle slipped"],
                "asks": ["Intros to Series A fintech funds"],
                "learnings": ["Channel partnerships convert faster with founder-led kickoff"],
                "next_30_days": ["Close two fintech pilots"],
                "summary": "February summary",
                "source_url": "https://example.com/feb-update",
                "video_url": "https://storage.example.com/feb.mp4",
                "video": {
                    "url": "https://storage.example.com/feb.mp4",
                    "content_type": "video/mp4",
                    "original_filename": "feb.mp4",
                    "storage_path": "vibe-raising/update-videos/org-1/user-1/feb.mp4",
                    "file_size_bytes": 45678,
                },
                "kpi_snapshot": [
                    {"metric_key": "revenue", "label": "Revenue", "value": "42000"},
                ],
            },
        )

        response = self.client.get("/api/v1/vibe-raising/updates/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["updates"]), 1)
        self.assertEqual(response.data["updates"][0]["month"], "February 2026")
        self.assertEqual(response.data["updates"][0]["summary"], "February summary")
        self.assertEqual(response.data["updates"][0]["sourceUrl"], "https://example.com/feb-update")
        self.assertEqual(response.data["updates"][0]["videoUrl"], "https://storage.example.com/feb.mp4")
        self.assertEqual(response.data["updates"][0]["videoContentType"], "video/mp4")
        self.assertEqual(response.data["updates"][0]["videoOriginalFilename"], "feb.mp4")
        self.assertEqual(
            response.data["updates"][0]["highlights"],
            "Closed a channel partnership\nShipped onboarding refresh",
        )
        self.assertEqual(response.data["updates"][0]["learnings"], "Channel partnerships convert faster with founder-led kickoff")
        self.assertEqual(response.data["updates"][0]["next30Days"], "Close two fintech pilots")
        self.assertEqual(response.data["updates"][0]["metrics"]["revenue"], "42000")

    def test_monthly_update_save_round_trips_display_config(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        self._seed_imported_revenue(company)

        response = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {
                "month": "March",
                "year": 2026,
                "highlights": "Closed two pilots",
                "challenges": "",
                "asks": "",
                "learnings": "",
                "next30Days": "",
                "metrics": {"revenue": "50000", "activeUsers": "3420"},
                "displayConfig": {
                    "snippetMetricKeys": ["revenue", "bogusKey"],
                    "fullMetricKeys": ["activeUsers"],
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        draft = MonthlyUpdateDraft.objects.get(organization__domain="acme.com", month=date(2026, 3, 1))
        self.assertEqual(
            draft.structured_memo["display_config"],
            {
                "snippet_metric_keys": ["revenue", "bogusKey"],
                "full_metric_keys": ["activeUsers", "revenue", "bogusKey"],
            },
        )
        self.assertEqual(
            response.data["update"]["displayConfig"],
            {
                "snippetMetricKeys": ["revenue", "bogusKey"],
                "fullMetricKeys": ["activeUsers", "revenue", "bogusKey"],
            },
        )

    def test_monthly_update_ignores_client_chart_totals(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="financial-brief.example", registered=True)
        snapshot = {
            "schemaVersion": "1",
            "targetMonth": "2026-03-01",
            "currency": "AUD",
            "performance": [
                {"month": "2026-03-01", "income": 10000, "expenses": 7000, "net": 3000},
            ],
            "revenueMix": [],
            "eventContribution": [],
            "overhead": [],
        }
        analysis = {"headline": "We finished March in surplus.", "bullets": ["Income exceeded expenses."]}

        response = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {
                "month": "March",
                "year": 2026,
                "financialSnapshot": snapshot,
                "conciseAnalysis": analysis,
                "presentationMode": "financial_charts_concise",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        draft = MonthlyUpdateDraft.objects.get(
            organization__domain="financial-brief.example",
            month=date(2026, 3, 1),
        )
        self.assertNotEqual(draft.structured_memo["financial_snapshot"], snapshot)
        self.assertIsNone(draft.structured_memo["financial_snapshot"])
        self.assertEqual(draft.structured_memo["concise_analysis"], analysis)
        self.assertEqual(draft.structured_memo["presentation_mode"], "financial_charts_concise")
        self.assertEqual(response.data["update"]["financialSnapshot"], draft.current_revision.snapshot.payload["charts"])
        self.assertEqual(response.data["update"]["conciseAnalysis"], analysis)

    def test_monthly_update_post_preserves_display_config_when_omitted(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        self._seed_imported_revenue(company)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 3, 1),
            status=MonthlyUpdateDraftStatus.READY,
            structured_memo={
                "kpi_snapshot": [
                    {"metric_key": "revenue", "label": "Revenue", "value": "42000"},
                ],
                "display_config": {
                    "snippet_metric_keys": ["revenue"],
                    "full_metric_keys": ["revenue", "activeUsers"],
                },
            },
        )

        response = self.client.post(
            "/api/v1/vibe-raising/updates/",
            {
                "month": "March",
                "year": 2026,
                "highlights": "Refreshed highlight",
                "challenges": "",
                "asks": "",
                "learnings": "",
                "next30Days": "",
                "metrics": {"revenue": "50000", "activeUsers": "3420"},
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        draft = MonthlyUpdateDraft.objects.get(organization=organization, month=date(2026, 3, 1))
        self.assertEqual(
            draft.structured_memo["display_config"],
            {
                "snippet_metric_keys": ["revenue"],
                "full_metric_keys": ["revenue", "activeUsers"],
            },
        )
        self.assertEqual(
            response.data["update"]["displayConfig"],
            {
                "snippetMetricKeys": ["revenue"],
                "fullMetricKeys": ["revenue", "activeUsers"],
            },
        )

    def test_monthly_updates_get_returns_metric_history(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 1, 1),
            status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
            structured_memo={
                "kpi_snapshot": [
                    {"metric_key": "revenue", "label": "Revenue", "value": "AUD 24,062.91"},
                    {"metric_key": "churn", "label": "Churn", "value": "2%"},
                    {"metric_key": "runway", "label": "Runway", "value": "18 months"},
                    {"metric_key": "pilotCount", "label": "Pilots", "value": "MAP cohort"},
                ],
            },
        )
        # February intentionally missing -> gap in the series.
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 3, 1),
            status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
            structured_memo={
                "kpi_snapshot": [
                    {"metric_key": "revenue", "label": "Revenue", "value": "AUD 13,684.16"},
                ],
            },
        )

        response = self.client.get("/api/v1/vibe-raising/updates/")

        self.assertEqual(response.status_code, 200)
        history = response.data["metricHistory"]
        self.assertEqual(
            history["revenue"]["points"],
            [
                {"month": "2026-01-01", "value": 24062.91, "valueText": "AUD 24,062.91"},
                {"month": "2026-03-01", "value": 13684.16, "valueText": "AUD 13,684.16"},
            ],
        )
        self.assertEqual(history["revenue"]["label"], "Revenue")
        self.assertEqual(history["churn"]["points"][0]["value"], 2.0)
        self.assertEqual(history["runway"]["points"][0]["value"], 18.0)
        self.assertNotIn("pilotCount", history)

    def test_metric_history_uses_xero_value_number(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 4, 1),
            status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
            structured_memo={
                "kpi_snapshot": [
                    {"metric_key": "activeUsers", "label": "Active Users", "value": "25"},
                ],
            },
        )
        StartupMetricObservation.objects.create(
            organization=organization,
            source_provider=ExternalServiceProvider.XERO,
            metric_key="revenue",
            metric_name="Revenue",
            value_text="AUD 3800.00",
            value_number=Decimal("3800.00"),
            unit="AUD",
            period_month=date(2026, 4, 1),
            confidence=1.0,
            source_metadata={"report_name": "ProfitAndLoss"},
        )

        response = self.client.get("/api/v1/vibe-raising/updates/")

        self.assertEqual(response.status_code, 200)
        history = response.data["metricHistory"]
        self.assertNotIn("revenue", history)
        self.assertEqual(history["activeUsers"]["points"][0]["value"], 25)

    def test_display_config_defaults_for_legacy_updates(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 2, 1),
            status=MonthlyUpdateDraftStatus.READY,
            published_at=timezone.now(),
            structured_memo={
                "kpi_snapshot": [
                    {"metric_key": "websiteVisitors", "label": "Website Visitors", "value": "1200"},
                    {"metric_key": "revenue", "label": "Revenue", "value": "42000"},
                    {"metric_key": "churn", "label": "Churn", "value": "2%"},
                    {"metric_key": "mrr", "label": "MRR", "value": "10000"},
                    {"metric_key": "runway", "label": "Runway", "value": "18 months"},
                    {"metric_key": "cashCollected", "label": "Cash Collected", "value": "39000"},
                ],
            },
        )

        response = self.client.get("/api/v1/vibe-raising/updates/")

        self.assertEqual(response.status_code, 200)
        config = response.data["updates"][0]["displayConfig"]
        # Catalog order, full = all valued metrics, snippet = first four.
        self.assertEqual(
            config["fullMetricKeys"],
            ["revenue", "mrr", "runway", "cashCollected", "churn", "websiteVisitors"],
        )
        self.assertEqual(
            config["snippetMetricKeys"],
            ["revenue", "mrr", "runway", "cashCollected"],
        )

    def test_investor_gets_403_on_company_endpoints(self):
        self.client.force_authenticate(user=self.user)
        VibeRaisingProfile.objects.create(
            user=self.user,
            role=VibeRaisingProfile.ROLE_INVESTOR,
            organization_name="Alpha Ventures",
        )

        company_response = self.client.post(
            "/api/v1/vibe-raising/companies/",
            {"name": "Acme Inc."},
            format="json",
        )
        active_response = self.client.post(
            "/api/v1/vibe-raising/active-company/",
            {"companyId": "33f3e9c7-85b0-458b-a3ee-7bb8b9f0d4f8"},
            format="json",
        )
        updates_response = self.client.get("/api/v1/vibe-raising/updates/")

        self.assertEqual(company_response.status_code, 403)
        self.assertEqual(active_response.status_code, 403)
        self.assertEqual(updates_response.status_code, 403)

    def test_switching_to_unowned_company_returns_404(self):
        self.client.force_authenticate(user=self.user)
        profile = VibeRaisingProfile.objects.create(user=self.user, role=VibeRaisingProfile.ROLE_FOUNDER)
        other_user = User.objects.create_user(email="other@example.com", password="password")
        other_profile = VibeRaisingProfile.objects.create(user=other_user, role=VibeRaisingProfile.ROLE_FOUNDER)
        other_company = VibeRaisingCompany.objects.create(profile=other_profile, name="Other Co")

        response = self.client.post(
            "/api/v1/vibe-raising/active-company/",
            {"companyId": str(other_company.id)},
            format="json",
        )

        self.assertEqual(response.status_code, 404)
        profile.refresh_from_db()
        self.assertIsNone(profile.active_company_id)

    def test_startup_update_bootstrap_returns_oauth_url_and_creates_binding(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company()

        response = self.client.post(
            "/api/v1/vibe-raising/startup-update/bootstrap/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["company"]["id"], str(company.id))
        self.assertEqual(response.data["company"]["domain"], "acme.com")
        self.assertIn("/integrations/connect/google?next=", response.data["oauthUrl"])
        self.assertIn(
            "http%3A%2F%2Flocalhost%3A5173%2Fvibe-raising%2Fcreate-update%3Femail_draft%3D1",
            response.data["oauthUrl"],
        )
        organization = Organization.objects.get(domain="acme.com")
        self.assertEqual(organization.name, "Acme Inc.")
        binding = UserStartupBinding.objects.get(user=self.user, organization=organization)
        self.assertTrue(binding.is_default_for_gmail)
        self.assertEqual(binding.role, "founder")

    def test_email_draft_routes_are_registered(self):
        self.assertEqual(
            reverse("vibe-raising-email-draft-start"),
            "/api/v1/vibe-raising/email-draft/start/",
        )
        self.assertEqual(
            reverse("vibe-raising-video-upload-session"),
            "/api/v1/vibe-raising/uploads/video/session/",
        )
        self.assertEqual(
            reverse("vibe-raising-video-upload-complete"),
            "/api/v1/vibe-raising/uploads/video/complete/",
        )
        self.assertEqual(
            resolve("/api/v1/vibe-raising/uploads/video/session/").url_name,
            "vibe-raising-video-upload-session",
        )
        self.assertEqual(
            reverse("vibe-raising-email-draft-status"),
            "/api/v1/vibe-raising/email-draft/status/",
        )
        self.assertEqual(
            reverse("vibe-raising-email-draft-latest"),
            "/api/v1/vibe-raising/email-draft/latest/",
        )
        self.assertEqual(
            reverse("vibe-raising-email-draft-active-run"),
            "/api/v1/vibe-raising/email-draft/active-run/",
        )
        self.assertEqual(
            reverse("vibe-raising-email-draft-run-status", args=["run-123"]),
            "/api/v1/vibe-raising/email-draft/runs/run-123/status/",
        )
        self.assertEqual(
            reverse("vibe-raising-email-draft-draft-results-latest"),
            "/api/v1/vibe-raising/email-draft/draft-results/",
        )
        self.assertEqual(
            reverse("vibe-raising-email-draft-draft-results", args=["run-123"]),
            "/api/v1/vibe-raising/email-draft/runs/run-123/draft-results/",
        )

    def test_startup_update_bootstrap_accepts_domainless_startup(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company(domain="")

        response = self.client.post(
            "/api/v1/vibe-raising/startup-update/bootstrap/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        company = VibeRaisingCompany.objects.get(profile__user=self.user)
        self.assertEqual(company.domain, "")
        self.assertEqual(company.organization.domain, f"startup-{company.pk}.invalid")

    @patch("vibe_raising.views.notify_valley_run_created")
    def test_startup_update_run_queues_source_checks_without_google(self, notify):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        response = self.client.post("/api/v1/vibe-raising/startup-update/run/", {}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["state"], "processing")
        self.assertFalse(response.data["googleConnected"])
        self.assertEqual(UserStartupBinding.objects.count(), 1)
        notify.assert_called_once_with(response.data["run"]["runId"])


    def test_startup_update_run_creates_or_reuses_open_run(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        GoogleConnection.objects.create(
            user=self.user,
            google_email="founder@gmail.com",
            refresh_token="refresh-token",
            scope="https://www.googleapis.com/auth/gmail.readonly",
        )

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            with self.captureOnCommitCallbacks(execute=True):
                first = self.client.post(
                    "/api/v1/vibe-raising/startup-update/run/",
                    {},
                    format="json",
                )
            second = self.client.post(
                "/api/v1/vibe-raising/startup-update/run/",
                {},
                format="json",
            )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.data["state"], "processing")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(ContentFactoryRun.objects.filter(workflow="startup_monthly_update").count(), 1)
        self.assertEqual(first.data["run"]["runId"], second.data["run"]["runId"])
        mock_notify.assert_called_once()

    def test_startup_update_run_returns_retryable_503_when_valley_dispatch_fails(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        GoogleConnection.objects.create(
            user=self.user,
            google_email="founder@gmail.com",
            refresh_token="refresh-token",
            scope="https://www.googleapis.com/auth/gmail.readonly",
        )

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            mock_notify.return_value = ValleyHarnessResult(
                ok=False,
                failure_kind="dns",
                detail="Failed to resolve 'valley-api'",
            )
            response = self.client.post(
                "/api/v1/vibe-raising/startup-update/run/",
                {},
                format="json",
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["error"], "valley_dispatch_failed")
        self.assertEqual(response.data["run"]["runId"], response.data["runId"])
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(run.result["_valley_meta"]["dispatch_status"], "failed")

    def test_startup_update_run_rejects_changing_sources_on_an_active_run(self):
        self.client.force_authenticate(user=self.user)
        _organization, _binding, run = self._create_active_gmail_run_with_slack_selection()
        original = dict(run.run_request)
        with patch("vibe_raising.views.notify_valley_run_created") as notify:
            response = self.client.post("/api/v1/vibe-raising/startup-update/run/",
                {"targetMonth": run.run_request["target_month"], "inputSources": ["gmail", "xero", "slack"]}, format="json")
        self.assertEqual(response.status_code, 409, response.data)
        run.refresh_from_db()
        self.assertEqual(run.run_request, original)
        self.assertEqual(run.current_step, "timeline_merge")
        notify.assert_not_called()


    def test_startup_update_run_maps_create_authority_error_to_connector_auth_response(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()

        with patch(
            "vibe_raising.views.create_startup_update_run",
            side_effect=ConnectorOAuthError("Slack authority was revoked"),
        ):
            response = self.client.post(
                "/api/v1/vibe-raising/startup-update/run/",
                {"inputSources": ["gmail", "slack"]},
                format="json",
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data, {"detail": "Slack authority was revoked"})

    def test_startup_update_run_keeps_active_authority_frozen(self):
        self.client.force_authenticate(user=self.user)
        _organization, _binding, run = self._create_active_gmail_run_with_slack_selection()
        with patch("vibe_raising.views.refresh_startup_update_run_source_context",
                side_effect=ConnectorOAuthError("Synthetic revoked authority")) as refresh, patch(
                "vibe_raising.views.notify_valley_run_created") as notify:
            response = self.client.post("/api/v1/vibe-raising/startup-update/run/",
                {"inputSources": ["gmail"]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        refresh.assert_not_called()
        notify.assert_not_called()


    def test_startup_update_status_returns_ready_with_form_shaped_draft(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company()
        google_connection = GoogleConnection.objects.create(
            user=self.user,
            google_email="founder@gmail.com",
            refresh_token="refresh-token",
            scope="https://www.googleapis.com/auth/gmail.readonly",
        )
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 3, 1),
            status="ready",
            structured_memo={
                "highlights": ["Closed two new pilots", "Revenue expanded"],
                "lowlights": ["Hiring is still slow", "Sales pipeline slipped"],
                "asks": ["Customer intros", "Hiring referrals"],
                "kpi_snapshot": [
                    {"label": "Revenue", "value": "$45,000"},
                    {"label": "Active Users", "value": "1250"},
                    {"label": "ARR", "value": "$500,000"},
                ],
            },
            rendered_markdown="# March Update",
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 2, 1),
            status="ready",
            structured_memo={
                "highlights": ["Launched v2"],
                "lowlights": ["Long onboarding"],
                "asks": ["Hiring referrals"],
                "kpi_snapshot": [{"label": "MRR", "value": "$10,000"}],
            },
            rendered_markdown="# February Update",
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 1, 1),
            status="ready",
            structured_memo={
                "highlights": ["Signed first customers"],
                "lowlights": ["Needed bug fixes"],
                "asks": ["Fundraising advice"],
                "kpi_snapshot": [{"label": "Runway", "value": "18 months"}],
            },
            rendered_markdown="# January Update",
        )

        response = self.client.get("/api/v1/vibe-raising/startup-update/status/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["state"], "ready")
        self.assertTrue(response.data["googleConnected"])
        self.assertEqual(response.data["company"]["id"], str(company.id))
        self.assertEqual(response.data["draft"]["month"], "March")
        self.assertEqual(response.data["draft"]["year"], 2026)
        self.assertEqual(response.data["draft"]["metrics"]["revenue"], "$45,000")
        self.assertEqual(response.data["draft"]["metrics"]["activeUsers"], "1250")
        self.assertEqual(response.data["draft"]["metrics"]["ARR"], "$500,000")
        self.assertEqual(response.data["draft"]["highlights"], "Closed two new pilots\nRevenue expanded")
        self.assertEqual(response.data["draft"]["challenges"], "Hiring is still slow\nSales pipeline slipped")
        self.assertEqual(response.data["draft"]["asks"], "Customer intros\nHiring referrals")
        self.assertEqual(len(response.data["draft"]["pastMonths"]), 2)
        self.assertEqual(response.data["draft"]["pastMonths"][0]["month"], "February 2026")

    @patch("vibe_raising.views.notify_valley_run_created")
    def test_email_draft_start_queues_source_checks_without_google(self, notify):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        response = self.client.post("/api/v1/vibe-raising/email-draft/start/",
            {"targetMonth": "2026-03-01"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["state"], "queued")
        self.assertFalse(response.data["gmailConnected"])
        self.assertIn("/integrations/connect/google?next=", response.data["authUrl"])
        self.assertEqual(UserStartupBinding.objects.count(), 1)
        notify.assert_called_once_with(response.data["runId"])


    def test_email_draft_status_returns_auth_required_until_gmail_connected(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()

        response = self.client.get("/api/v1/vibe-raising/email-draft/status/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["state"], "auth_required")
        self.assertFalse(response.data["gmailConnected"])
        self.assertIn("/integrations/connect/google?next=", response.data["authUrl"])
        self.assertIsNone(response.data["runId"])
        self.assertEqual(response.data["pastMonths"], [])

    @patch("vibe_raising.views.notify_valley_run_created")
    def test_status_keeps_all_failed_source_checks_when_gmail_is_disconnected(self, notify):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        started = self.client.post(
            "/api/v1/vibe-raising/email-draft/start/",
            {"inputSources": ["gmail", "slack"]},
            format="json",
        )
        self.assertEqual(started.status_code, 201, started.data)
        run = ContentFactoryRun.objects.get(run_id=started.data["runId"])
        checks = [
            {"source": "gmail", "status": "failed", "code": "not_connected"},
            {"source": "slack", "status": "failed", "code": "not_connected"},
        ]
        run.status = ContentFactoryRunStatus.FAILED
        run.error = "Connect Gmail and Slack before continuing."
        run.result = {"source_preflight": {"checks": checks}}
        run.save(update_fields=["status", "error", "result", "updated_at"])

        for route in ("email-draft/status/", "startup-update/status/"):
            with self.subTest(route=route):
                response = self.client.get(f"/api/v1/vibe-raising/{route}")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["state"], "failed")
                self.assertEqual(response.data["error"], run.error)
                self.assertFalse(response.data["hasGmailScope"])
                payload = response.data.get("run") or response.data
                self.assertEqual(payload["sourceChecks"], checks)

    def test_email_draft_start_creates_or_reuses_open_run(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            with self.captureOnCommitCallbacks(execute=True):
                first = self.client.post(
                    "/api/v1/vibe-raising/email-draft/start/",
                    {},
                    format="json",
                )
            second = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {},
                format="json",
            )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.data["state"], "queued")
        self.assertIsInstance(first.data['updateId'], int)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.data['updateId'], first.data['updateId'])
        self.assertEqual(ContentFactoryRun.objects.filter(workflow="startup_monthly_update").count(), 1)
        self.assertEqual(first.data["runId"], second.data["runId"])
        mock_notify.assert_called_once()

        run = ContentFactoryRun.objects.get(run_id=first.data["runId"])
        self.assertEqual(run.run_request["window_months"], DEFAULT_BACKFILL_MONTHS)
        self.assertEqual(run.run_request["google_connection_id"], google_connection.id)

    @patch("vibe_raising.views.notify_valley_run_created")
    @patch("vibe_raising.views.mark_sources_sync_requested")
    @patch("vibe_raising.views.refresh_linear_activity_selections")
    def test_email_draft_start_does_not_full_sync_linear_or_luma(
        self,
        mock_refresh_linear_scope,
        mock_sync_sources,
        mock_notify,
    ):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        organization, _profile = resolve_or_create_profile(domain="acme.com")
        linear_connection = ExternalServiceConnection.objects.create(
            user=self.user,
            organization=organization,
            provider=ExternalServiceProvider.LINEAR,
            account_label="Acme Linear",
            status="connected",
        )
        ExternalServiceConnection.objects.create(
            user=self.user,
            organization=organization,
            provider=ExternalServiceProvider.LUMA,
            account_label="Acme Luma",
            status="connected",
        )

        response = self.client.post(
            "/api/v1/vibe-raising/email-draft/start/",
            {
                "inputSources": ["linear", "luma"],
                "targetMonth": "2026-03-01",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        mock_refresh_linear_scope.assert_not_called()
        mock_sync_sources.assert_not_called()
        mock_notify.assert_called_once_with(response.data["runId"])
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(run.run_request["input_sources"], ["linear", "luma"])

    @patch("startup_updates.services.timezone.now")
    def test_email_draft_start_creates_single_target_month_run_with_partial_current_window(self, mock_now):
        mock_now.return_value = datetime(2026, 4, 26, 5, 30, tzinfo=dt_timezone.utc)
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    "/api/v1/vibe-raising/email-draft/start/",
                    {"targetMonth": "2026-04-01"},
                    format="json",
                )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["targetMonth"], "2026-04-01")
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(run.run_request["target_month"], "2026-04-01")
        self.assertEqual(run.run_request["current_month"], "2026-04-01")
        self.assertEqual(run.run_request["draft_months"], ["2026-04-01"])
        self.assertEqual(run.run_request["backfill_window_start"], "2026-04-01T00:00:00+00:00")
        self.assertEqual(run.run_request["backfill_window_end"], "2026-04-26T05:29:59.999999+00:00")
        mock_notify.assert_called_once_with(run.run_id)

    @patch("startup_updates.services.timezone.now")
    def test_email_draft_start_rejects_future_target_month(self, mock_now):
        mock_now.return_value = datetime(2026, 4, 26, 5, 30, tzinfo=dt_timezone.utc)
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()

        response = self.client.post(
            "/api/v1/vibe-raising/email-draft/start/",
            {"targetMonth": "2026-05-01"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("future", response.data["error"])

    @patch("startup_updates.services.timezone.now")
    def test_email_draft_start_newer_draft_does_not_block_older_selected_month(self, mock_now):
        mock_now.return_value = datetime(2026, 4, 26, 5, 30, tzinfo=dt_timezone.utc)
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 4, 1),
            status=MonthlyUpdateDraftStatus.READY,
            structured_memo={"highlights": ["April already exists"]},
        )

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    "/api/v1/vibe-raising/email-draft/start/",
                    {"targetMonth": "2026-03-01"},
                    format="json",
                )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["targetMonth"], "2026-03-01")
        self.assertEqual(ContentFactoryRun.objects.filter(workflow="startup_monthly_update").count(), 1)
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(run.run_request["target_month"], "2026-03-01")
        self.assertEqual(run.run_request["draft_months"], ["2026-03-01"])
        mock_notify.assert_called_once_with(run.run_id)

    @patch("startup_updates.services.timezone.now")
    def test_email_draft_start_returns_conflict_for_open_run_in_different_month(self, mock_now):
        mock_now.return_value = datetime(2026, 4, 26, 5, 30, tzinfo=dt_timezone.utc)
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        active_run = create_startup_update_run(
            organization=organization,
            binding=binding,
            target_month=date(2026, 4, 1),
        )

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            response = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {"targetMonth": "2026-03-01"},
                format="json",
            )

        self.assertEqual(response.status_code, 409)
        active_run.refresh_from_db()
        self.assertEqual(active_run.run_request['target_month'], '2026-04-01')
        self.assertEqual(active_run.status, ContentFactoryRunStatus.QUEUED)
        self.assertEqual(ContentFactoryRun.objects.filter(workflow="startup_monthly_update").count(), 1)
        mock_notify.assert_not_called()

    def test_email_draft_start_returns_retryable_503_when_valley_dispatch_fails(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            mock_notify.return_value = ValleyHarnessResult(
                ok=False,
                failure_kind="dns",
                detail="Failed to resolve 'valley-api'",
            )
            response = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {},
                format="json",
            )

        # The run and update are saved, so a dispatch failure is a delayed
        # start, not an error: the run self-heals on the next status poll.
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["code"], "pulse_start_delayed")
        self.assertTrue(response.data["startDelayed"])
        run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        valley_meta = run.result["_valley_meta"]
        self.assertEqual(valley_meta["dispatch_status"], "failed")
        self.assertEqual(valley_meta["last_dispatch_error_kind"], "dns")
        self.assertIn("Failed to resolve", valley_meta["last_dispatch_error"])

        with patch("vibe_raising.views.notify_valley_run_created") as mock_retry_notify:
            mock_retry_notify.return_value = ValleyHarnessResult(
                ok=True,
                payload={"job_id": "job-123", "status": "queued"},
            )
            retry = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {},
                format="json",
            )

        self.assertEqual(retry.status_code, 200)
        self.assertIsInstance(retry.data['updateId'], int)
        self.assertEqual(retry.data["runId"], run.run_id)
        run.refresh_from_db()
        self.assertEqual(run.result["_valley_meta"]["dispatch_status"], "queued")
        mock_retry_notify.assert_called_once_with(run.run_id)

    def test_email_draft_start_regenerates_when_selected_sources_exceed_reusable_drafts(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()

        with patch("vibe_raising.views.notify_valley_run_created"):
            with self.captureOnCommitCallbacks(execute=True):
                first = self.client.post(
                    "/api/v1/vibe-raising/email-draft/start/",
                    {},
                    format="json",
                )

        self.assertEqual(first.status_code, 201)
        original_run = ContentFactoryRun.objects.get(run_id=first.data["runId"])
        organization = Organization.objects.get(id=original_run.run_request["organization_id"])
        original_run.status = ContentFactoryRunStatus.COMPLETED
        original_run.save(update_fields=["status", "updated_at"])
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            run=original_run,
            month=date(2026, 3, 1),
            status=MonthlyUpdateDraftStatus.READY,
            structured_memo={"summary": "Existing Gmail-only draft"},
        )

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    "/api/v1/vibe-raising/email-draft/start/",
                    {"inputSources": ["gmail", "xero"]},
                    format="json",
                )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["state"], "queued")
        self.assertIsInstance(response.data['updateId'], int)
        self.assertEqual(ContentFactoryRun.objects.filter(workflow="startup_monthly_update").count(), 2)
        regenerated_run = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(regenerated_run.run_request["input_sources"], ["gmail", "xero"])
        self.assertNotEqual(regenerated_run.run_id, original_run.run_id)
        mock_notify.assert_called_once_with(regenerated_run.run_id)

    def test_email_draft_start_rejects_changing_sources_on_an_active_run(self):
        self.client.force_authenticate(user=self.user)
        _organization, _binding, run = self._create_active_gmail_run_with_slack_selection()
        original = dict(run.run_request)
        with patch("vibe_raising.views.notify_valley_run_created") as notify:
            response = self.client.post("/api/v1/vibe-raising/email-draft/start/",
                {"inputSources": ["gmail", "xero", "slack"]}, format="json")
        self.assertEqual(response.status_code, 409, response.data)
        run.refresh_from_db()
        self.assertEqual(run.run_request, original)
        self.assertEqual(run.current_step, "timeline_merge")
        notify.assert_not_called()


    def test_email_draft_start_maps_create_authority_error_to_connector_auth_response(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()

        with patch(
            "vibe_raising.views.create_startup_update_run",
            side_effect=ConnectorOAuthError("Slack authority was revoked"),
        ):
            response = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {"inputSources": ["gmail", "slack"]},
                format="json",
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data, {"detail": "Slack authority was revoked"})

    def test_email_draft_start_redispatches_without_replacing_frozen_authority(self):
        self.client.force_authenticate(user=self.user)
        _organization, _binding, run = self._create_active_gmail_run_with_slack_selection()
        run.status = ContentFactoryRunStatus.QUEUED
        run.save(update_fields=["status", "updated_at"])
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now()-timedelta(minutes=1))
        with patch("vibe_raising.views.refresh_startup_update_run_source_context",
                side_effect=ConnectorOAuthError("Synthetic revoked authority")) as refresh, patch(
                "vibe_raising.views.notify_valley_run_created") as notify:
            response = self.client.post("/api/v1/vibe-raising/email-draft/start/",
                {"targetMonth": run.run_request["target_month"], "inputSources": ["gmail"]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["runId"], run.run_id)
        refresh.assert_not_called()
        notify.assert_called_once_with(run.run_id)


    def test_email_draft_start_keeps_active_authority_frozen(self):
        self.client.force_authenticate(user=self.user)
        _organization, _binding, run = self._create_active_gmail_run_with_slack_selection()
        with patch("vibe_raising.views.refresh_startup_update_run_source_context",
                side_effect=ConnectorOAuthError("Synthetic revoked authority")) as refresh, patch(
                "vibe_raising.views.notify_valley_run_created") as notify:
            response = self.client.post("/api/v1/vibe-raising/email-draft/start/",
                {"targetMonth": run.run_request["target_month"], "inputSources": ["gmail"]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        refresh.assert_not_called()
        notify.assert_not_called()


    def test_email_draft_start_redispatches_stale_queued_run(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()
        with patch("vibe_raising.views.notify_valley_run_created", return_value=ValleyHarnessResult(
                ok=True, payload={"job_id": "queued-job", "status": "queued"})) as mock_notify:
            first = self.client.post("/api/v1/vibe-raising/email-draft/start/",
                {"targetMonth": "2026-03-01"}, format="json")
            self.assertEqual(first.status_code, 201, first.data)
            run = ContentFactoryRun.objects.get(run_id=first.data['runId'])
            self.assertEqual(run.run_request['update_id'], first.data['updateId'])
            ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(minutes=5))
            mock_notify.reset_mock()
            response = self.client.post("/api/v1/vibe-raising/email-draft/start/",
                {"targetMonth": "2026-03-01", "updateId": first.data['updateId']}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['state'], 'queued')
        self.assertEqual(response.data['runId'], run.run_id)
        self.assertEqual(ContentFactoryRun.objects.filter(workflow='startup_monthly_update').count(), 1)
        mock_notify.assert_called_once_with(run.run_id)

    def test_email_draft_start_preserves_other_connection_open_run(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )

        other_user = User.objects.create_user(
            email="other-founder@example.com",
            password="password",
            first_name="Other",
            last_name="Founder",
            role="participant",
        )
        other_connection = self._create_google_connection(
            user=other_user,
            email="other-founder@gmail.com",
            refresh_token="other-refresh-token",
        )
        other_binding = UserStartupBinding.objects.create(
            user=other_user,
            organization=organization,
            google_connection=other_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        other_run = create_startup_update_run(
            organization=organization,
            binding=other_binding,
        )

        with patch("vibe_raising.views.notify_valley_run_created") as mock_notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    "/api/v1/vibe-raising/email-draft/start/",
                    {},
                    format="json",
                )

        self.assertEqual(response.status_code, 409)
        other_run.refresh_from_db()
        self.assertEqual(other_run.run_request['google_connection_id'], other_connection.id)
        self.assertEqual(other_run.status, ContentFactoryRunStatus.QUEUED)
        self.assertEqual(ContentFactoryRun.objects.filter(organization=organization).count(), 1)
        mock_notify.assert_not_called()

    def test_email_draft_status_reports_queued_then_running_for_open_run(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = GoogleConnection.objects.create(
            user=self.user,
            google_email="founder@gmail.com",
            refresh_token="refresh-token",
            scope="https://www.googleapis.com/auth/gmail.readonly",
        )
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        run = create_startup_update_run(
            organization=organization,
            binding=binding,
        )

        queued_response = self.client.get("/api/v1/vibe-raising/email-draft/status/")

        self.assertEqual(queued_response.status_code, 200)
        self.assertEqual(queued_response.data["state"], "queued")
        self.assertEqual(queued_response.data["runId"], run.run_id)
        self.assertEqual(queued_response.data["status"], ContentFactoryRunStatus.QUEUED)
        self.assertEqual(
            list(queued_response.data["stepStates"].keys()),
            run.step_order,
        )

        run.status = ContentFactoryRunStatus.RUNNING
        run.current_step = "event_extraction"
        run.save(update_fields=["status", "current_step", "updated_at"])

        running_response = self.client.get("/api/v1/vibe-raising/email-draft/status/")

        self.assertEqual(running_response.status_code, 200)
        self.assertEqual(running_response.data["state"], "running")
        self.assertEqual(running_response.data["runId"], run.run_id)
        self.assertEqual(running_response.data["status"], ContentFactoryRunStatus.RUNNING)
        self.assertEqual(running_response.data["currentStep"], "event_extraction")

    def test_email_draft_status_surfaces_a_processing_limit_without_hiding_the_saved_draft(self):
        from startup_updates.execution import PULSE_CHECKPOINT_SIZE_ERROR

        self.client.force_authenticate(user=self.user)
        _, company = self._create_founder_company()
        draft = MonthlyUpdateDraft.objects.create(organization=company.organization, month=date(2026, 8, 1))
        # "Try again" is offered only to the founder who started the run,
        # because that is who the resume endpoint accepts.
        binding = UserStartupBinding.objects.create(
            user=self.user, organization=company.organization, role="founder", is_default_for_gmail=True,
        )
        run = ContentFactoryRun.objects.create(
            workflow="startup_monthly_update", run_id="pulse-size-stop", domain=company.domain,
            organization=company.organization, status=ContentFactoryRunStatus.BLOCKED,
            current_step="groundedness_review", resume_available=True,
            error="Your draft is saved. MLAI paused while recording its factual review progress.",
            result={"failure": {"code": PULSE_CHECKPOINT_SIZE_ERROR, "step": "groundedness_review"}},
            run_request={"update_id": draft.pk, "input_sources": [], "target_month": "2026-08-01",
                "binding_id": binding.pk},
        )
        draft.run = run
        draft.rendered_markdown = "A synthetic draft."
        draft.save(update_fields=["run", "rendered_markdown"])
        path = f"/api/v1/vibe-raising/email-draft/runs/{run.run_id}/status/"
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["state"], "failed")
        self.assertEqual(response.data["status"], "failed")
        self.assertEqual(response.data["terminalState"], "failed")
        self.assertTrue(response.data["canRetry"])
        self.assertEqual(response.data["error"], run.error)
        self.assertIsNotNone(response.data["draft"])

        run.result = {"failure": {"code": "OTHER_BLOCKED_REASON"}}
        run.save(update_fields=["result"])
        legacy = self.client.get(path)
        self.assertEqual(legacy.data["state"], "running")
        self.assertEqual(legacy.data["status"], "blocked")
        self.assertFalse(legacy.data["canRetry"])

    def test_email_draft_status_ignores_open_run_for_other_connection(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )

        other_user = User.objects.create_user(
            email="other-founder-status@example.com",
            password="password",
            first_name="Other",
            last_name="Founder",
            role="participant",
        )
        other_connection = self._create_google_connection(
            user=other_user,
            email="other-founder-status@gmail.com",
            refresh_token="other-refresh-token-status",
        )
        other_binding = UserStartupBinding.objects.create(
            user=other_user,
            organization=organization,
            google_connection=other_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        other_run = create_startup_update_run(
            organization=organization,
            binding=other_binding,
        )

        response = self.client.get("/api/v1/vibe-raising/email-draft/status/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["state"], "failed")
        self.assertIsNone(response.data["runId"])
        self.assertNotEqual(response.data["runId"], other_run.run_id)

    def test_email_draft_status_returns_completed_payload_with_editor_shape(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company()
        google_connection = GoogleConnection.objects.create(
            user=self.user,
            google_email="founder@gmail.com",
            refresh_token="refresh-token",
            scope="https://www.googleapis.com/auth/gmail.readonly",
        )
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 3, 1),
            status="ready",
            structured_memo={
                "highlights": ["Closed two new pilots", "Revenue expanded"],
                "lowlights": ["Hiring is still slow", "Sales pipeline slipped"],
                "asks": ["Customer intros", "Hiring referrals"],
                "kpi_snapshot": [
                    {"metric_key": "revenue", "label": "Revenue", "value": "$45,000"},
                    {"metric_key": "activeUsers", "label": "Active Users", "value": "1250"},
                ],
            },
            rendered_markdown="# March Update",
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 2, 1),
            status="ready",
            structured_memo={
                "highlights": ["Launched v2"],
                "lowlights": ["Long onboarding"],
                "asks": ["Hiring referrals"],
                "kpi_snapshot": [{"metric_key": "mrr", "label": "MRR", "value": "$10,000"}],
            },
            rendered_markdown="# February Update",
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            month=date(2026, 1, 1),
            status="ready",
            structured_memo={
                "highlights": ["Signed first customers"],
                "lowlights": ["Needed bug fixes"],
                "asks": ["Fundraising advice"],
                "kpi_snapshot": [{"metric_key": "runway", "label": "Runway", "value": "18 months"}],
            },
            rendered_markdown="# January Update",
        )

        response = self.client.get("/api/v1/vibe-raising/email-draft/status/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["state"], "completed")
        self.assertTrue(response.data["gmailConnected"])
        self.assertEqual(response.data["company"]["id"], str(company.id))
        self.assertEqual(response.data["currentMonth"]["month"], "March")
        self.assertEqual(response.data["currentMonth"]["year"], 2026)
        self.assertEqual(response.data["currentMonth"]["metrics"]["revenue"], "$45,000")
        self.assertEqual(response.data["currentMonth"]["metrics"]["activeUsers"], "1250")
        self.assertEqual(response.data["currentMonth"]["highlights"], "Closed two new pilots\nRevenue expanded")
        self.assertEqual(response.data["currentMonth"]["challenges"], "Hiring is still slow\nSales pipeline slipped")
        self.assertEqual(response.data["currentMonth"]["asks"], "Customer intros\nHiring referrals")
        self.assertEqual([item["month"] for item in response.data["pastMonths"]], ["January", "February"])
        self.assertEqual(response.data["draft"]["month"], "March")
        self.assertEqual(response.data["draft"]["highlights"], "Closed two new pilots\nRevenue expanded")
        self.assertEqual(response.data["draft"]["pastMonths"][0]["month"], "February 2026")

    def test_email_draft_active_run_returns_null_without_open_run(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        self._create_google_connection()

        response = self.client.get("/api/v1/vibe-raising/email-draft/active-run/")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data)

    def test_email_draft_active_run_returns_progress_payload(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        run = create_startup_update_run(
            organization=organization,
            binding=binding,
        )
        run.status = ContentFactoryRunStatus.RUNNING
        run.current_step = "gmail_backfill"
        run.result = {
            "_valley_meta": {"last_heartbeat_at": "2026-03-30T04:05:06+00:00"},
        }
        run.save(update_fields=["status", "current_step", "result", "updated_at"])

        response = self.client.get("/api/v1/vibe-raising/email-draft/active-run/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["state"], "running")
        self.assertEqual(response.data["runId"], run.run_id)
        self.assertEqual(response.data["displayStage"], "Scanning recent Gmail messages")
        self.assertEqual(response.data["lastHeartbeatAt"], "2026-03-30T04:05:06+00:00")
        self.assertEqual(response.data["binding"]["id"], binding.id)
        self.assertEqual(response.data["binding"]["googleConnectionId"], google_connection.id)

    @patch("vibe_raising.views.cancel_valley_run")
    def test_email_draft_cancel_marks_run_cancelled_and_clears_active_run(self, mock_cancel_valley_run):
        mock_cancel_valley_run.return_value = {
            "run_id": "ignored",
            "revoke_requested": True,
            "revoke_succeeded": True,
            "revoked_job_ids": ["job-1"],
            "missing_job_ids": [],
        }
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        run = create_startup_update_run(
            organization=organization,
            binding=binding,
        )
        run.status = ContentFactoryRunStatus.RUNNING
        run.current_step = "event_extraction"
        run.save(update_fields=["status", "current_step", "updated_at"])
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            run=run,
            month=date(2026, 3, 1),
            status="draft",
            structured_memo={"highlights": ["Pending March update"]},
            rendered_markdown="",
        )
        StartupEvent.objects.create(
            organization=organization,
            run=run,
            canonical_key="march_customer_win",
            event_type="customer_win",
            title="Won a March customer",
            month_bucket=date(2026, 3, 1),
        )
        StartupMetricObservation.objects.create(
            organization=organization,
            run=run,
            metric_key="revenue",
            metric_name="Revenue",
            value_text="$45,000",
            period_month=date(2026, 3, 1),
        )

        response = self.client.post(
            f"/api/v1/vibe-raising/email-draft/runs/{run.run_id}/cancel/",
            {},
            format="json",
        )
        active_run_response = self.client.get("/api/v1/vibe-raising/email-draft/active-run/")
        status_response = self.client.get(
            f"/api/v1/vibe-raising/email-draft/runs/{run.run_id}/status/",
        )

        run.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], ContentFactoryRunStatus.CANCELLED)
        self.assertTrue(response.data["cancel_applied"])
        self.assertEqual(response.data["cleanup"]["drafts_deleted"], 1)
        self.assertEqual(response.data["cleanup"]["events_deleted"], 1)
        self.assertEqual(response.data["cleanup"]["metrics_deleted"], 1)
        self.assertTrue(response.data["revoke_requested"])
        self.assertTrue(response.data["revoke_succeeded"])
        self.assertEqual(run.status, ContentFactoryRunStatus.CANCELLED)
        self.assertFalse(MonthlyUpdateDraft.objects.filter(run=run).exists())
        self.assertFalse(StartupEvent.objects.filter(run=run).exists())
        self.assertFalse(StartupMetricObservation.objects.filter(run=run).exists())

        self.assertEqual(active_run_response.status_code, 200)
        self.assertIsNone(active_run_response.data)
        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(status_response.data["state"], "cancelled")
        mock_cancel_valley_run.assert_called_once_with(run.run_id)

    def test_email_draft_run_status_and_results_are_scoped_to_requested_run(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        older_run = create_startup_update_run(
            organization=organization,
            binding=binding,
        )
        older_run.status = ContentFactoryRunStatus.COMPLETED
        older_run.current_step = "groundedness_review"
        older_run.result = {
            "generated_draft_months": ["2026-03-01"],
            "_valley_meta": {"last_heartbeat_at": "2026-03-30T02:00:00+00:00"},
        }
        older_run.save(update_fields=["status", "current_step", "result", "updated_at"])
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            run=older_run,
            month=date(2026, 3, 1),
            status="ready",
            structured_memo={
                "highlights": ["March highlight", "March second highlight"],
                "lowlights": ["March challenge", "March second challenge"],
                "asks": ["March ask", "March second ask"],
                "learnings": ["March learning"],
                "next_30_days": ["March next step"],
                "kpi_snapshot": [{"metric_key": "revenue", "label": "Revenue", "value": "$45,000"}],
            },
            rendered_markdown="# March Update",
        )

        newer_run = create_startup_update_run(
            organization=organization,
            binding=binding,
        )
        newer_run.status = ContentFactoryRunStatus.COMPLETED
        newer_run.current_step = "groundedness_review"
        newer_run.result = {
            "generated_draft_months": ["2026-04-01"],
        }
        newer_run.save(update_fields=["status", "current_step", "result", "updated_at"])
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            run=newer_run,
            month=date(2026, 4, 1),
            status="ready",
            structured_memo={
                "highlights": ["April highlight"],
                "lowlights": ["April challenge"],
                "asks": ["April ask"],
                "kpi_snapshot": [{"metric_key": "revenue", "label": "Revenue", "value": "$52,000"}],
            },
            rendered_markdown="# April Update",
        )

        status_response = self.client.get(
            f"/api/v1/vibe-raising/email-draft/runs/{older_run.run_id}/status/",
        )
        results_response = self.client.get(
            f"/api/v1/vibe-raising/email-draft/runs/{older_run.run_id}/draft-results/",
        )

        progress_response = self.client.get(
            f"/api/v1/vibe-raising/email-draft/runs/{older_run.run_id}/status/", {"view": "progress"},
        )
        self.assertEqual(progress_response.status_code, 200)
        self.assertEqual(progress_response.data["state"], "completed")
        self.assertEqual(progress_response.data["progress"], status_response.data["progress"])
        self.assertIsNone(progress_response.data["draft"])
        self.assertIsNone(progress_response.data["currentMonth"])
        self.assertFalse(any("artifacts" in step for step in progress_response.data["stepStates"].values()))

        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(status_response.data["state"], "completed")
        self.assertEqual(status_response.data["runId"], older_run.run_id)
        self.assertEqual(status_response.data["generatedDraftMonths"], ["2026-03-01"])
        self.assertEqual(status_response.data["currentMonth"]["month"], "March")
        self.assertEqual(status_response.data["currentMonth"]["metrics"]["revenue"], "$45,000")
        self.assertEqual(status_response.data["currentMonth"]["highlights"], "March highlight\nMarch second highlight")
        self.assertEqual(status_response.data["currentMonth"]["challenges"], "March challenge\nMarch second challenge")
        self.assertEqual(status_response.data["currentMonth"]["asks"], "March ask\nMarch second ask")
        self.assertEqual(status_response.data["currentMonth"]["learnings"], "March learning")
        self.assertEqual(status_response.data["currentMonth"]["next30Days"], "March next step")

        self.assertEqual(results_response.status_code, 200)
        self.assertEqual(results_response.data["runId"], older_run.run_id)
        self.assertEqual(results_response.data["currentMonth"]["month"], "March")
        self.assertEqual(results_response.data["currentMonth"]["highlights"], "March highlight\nMarch second highlight")
        self.assertEqual(results_response.data["draft"]["month"], "March")
        self.assertEqual(results_response.data["draft"]["metrics"]["revenue"], "$45,000")
        self.assertEqual(results_response.data["draft"]["highlights"], "March highlight\nMarch second highlight")
        self.assertEqual(results_response.data["draft"]["challenges"], "March challenge\nMarch second challenge")
        self.assertEqual(results_response.data["draft"]["asks"], "March ask\nMarch second ask")
        self.assertEqual(results_response.data["draft"]["learnings"], "March learning")
        self.assertEqual(results_response.data["draft"]["next30Days"], "March next step")
        self.assertNotIn("March learning", results_response.data["draft"]["highlights"])
        self.assertNotIn("March next step", results_response.data["draft"]["asks"])
        self.assertEqual(results_response.data["months"][0]["month"], "March")
        self.assertEqual(results_response.data["months"][0]["highlights"], "March highlight\nMarch second highlight")

    def test_email_draft_results_do_not_hydrate_live_revenue(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        run = create_startup_update_run(
            organization=organization,
            binding=binding,
        )
        run.status = ContentFactoryRunStatus.COMPLETED
        run.current_step = "groundedness_review"
        run.result = {"generated_draft_months": ["2026-03-01", "2026-04-01"]}
        run.save(update_fields=["status", "current_step", "result", "updated_at"])
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            run=run,
            month=date(2026, 4, 1),
            status="ready",
            structured_memo={
                "highlights": ["April highlight"],
                "kpi_snapshot": [{"metric_key": "activeUsers", "label": "Active Users", "value": "25"}],
            },
            rendered_markdown="# April Update",
        )
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            run=run,
            month=date(2026, 3, 1),
            status="ready",
            structured_memo={
                "highlights": ["March highlight"],
                "kpi_snapshot": [{"metric_key": "activeUsers", "label": "Active Users", "value": "20"}],
            },
            rendered_markdown="# March Update",
        )
        StartupMetricObservation.objects.create(
            organization=organization,
            run=run,
            source_provider=ExternalServiceProvider.XERO,
            metric_key="revenue",
            metric_name="Revenue",
            value_text="AUD 3800.00",
            value_number=Decimal("3800.00"),
            unit="AUD",
            period_month=date(2026, 4, 1),
            confidence=1.0,
            source_metadata={"report_name": "ProfitAndLoss"},
        )
        StartupMetricObservation.objects.create(
            organization=organization,
            run=run,
            source_provider=ExternalServiceProvider.XERO,
            metric_key="revenue",
            metric_name="Revenue",
            value_text="AUD 2735.75",
            value_number=Decimal("2735.75"),
            unit="AUD",
            period_month=date(2026, 3, 1),
            confidence=1.0,
            source_metadata={"report_name": "ProfitAndLoss"},
        )

        response = self.client.get(
            f"/api/v1/vibe-raising/email-draft/runs/{run.run_id}/draft-results/",
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("revenue", response.data["draft"]["metrics"])
        self.assertEqual(response.data["draft"]["metrics"]["activeUsers"], "25")
        self.assertNotIn("revenue", response.data["draft"]["pastMonths"][0]["metrics"])
        self.assertNotIn("revenue", response.data["currentMonth"]["metrics"])
        self.assertNotIn("revenue", response.data["pastMonths"][0]["metrics"])
        stored_draft = MonthlyUpdateDraft.objects.get(organization=organization, month=date(2026, 4, 1))
        self.assertNotIn(
            "revenue",
            [item.get("metric_key") for item in stored_draft.structured_memo["kpi_snapshot"]],
        )

    def test_upsert_monthly_update_draft_replace_overwrites_prior_run_draft(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        prior_run = create_startup_update_run(organization=organization, binding=binding)
        upsert_monthly_update_draft(
            organization=organization,
            month=date(2026, 5, 1),
            run=prior_run,
            structured_memo={
                "highlights": ["Stale alpha", "Shared gamma"],
                "asks": ["Old ask"],
            },
            model_name="prior-model",
        )
        prior_run.status = ContentFactoryRunStatus.COMPLETED
        prior_run.save(update_fields=["status", "updated_at"])

        fresh_run = create_startup_update_run(organization=organization, binding=binding)
        self.assertNotEqual(fresh_run.run_id, prior_run.run_id)

        # A forced regenerate (replace=True) from a *different* run overwrites the
        # stale draft outright instead of merging, so old dot points do not linger.
        replaced = upsert_monthly_update_draft(
            organization=organization,
            month=date(2026, 5, 1),
            run=fresh_run,
            structured_memo={"highlights": ["Fresh delta"]},
            model_name="fresh-model",
            replace=True,
        )

        self.assertEqual(replaced.run_id, fresh_run.pk)
        self.assertEqual(replaced.structured_memo.get("highlights"), ["Fresh delta"])
        self.assertNotIn("asks", replaced.structured_memo)
        self.assertNotIn("Stale alpha", str(replaced.structured_memo))

    def test_generated_monthly_update_uses_saved_run_visibility_and_preserves_existing(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        company.organization = organization
        company.default_audience_visibility = ["community", "investors"]
        company.save(update_fields=["organization", "default_audience_visibility", "updated_at"])
        google_connection = self._create_google_connection()
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        run = create_startup_update_run(organization=organization, binding=binding,
            target_month=date(2026, 5, 1), audience_visibility=["community"])

        draft = upsert_monthly_update_draft(
            organization=organization,
            month=date(2026, 5, 1),
            run=run,
            structured_memo={"highlights": ["Generated highlight"]},
            model_name="generated-model",
        )

        self.assertEqual(draft.audience_visibility, ["community"])

        company.default_audience_visibility = ["just_me"]
        company.save(update_fields=["default_audience_visibility", "updated_at"])
        replaced = upsert_monthly_update_draft(
            organization=organization,
            month=date(2026, 5, 1),
            run=run,
            structured_memo={"highlights": ["Regenerated highlight"]},
            model_name="generated-model",
            replace=True,
        )

        self.assertEqual(replaced.audience_visibility, ["community"])

    def test_generated_monthly_update_accepts_explicit_audience_visibility(self):
        self.client.force_authenticate(user=self.user)
        _profile, company = self._create_founder_company(domain="acme.com", registered=True)
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        company.organization = organization
        company.default_audience_visibility = ["community"]
        company.save(update_fields=["organization", "default_audience_visibility", "updated_at"])
        google_connection = self._create_google_connection()
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        run = create_startup_update_run(organization=organization, binding=binding)

        draft = upsert_monthly_update_draft(
            organization=organization,
            month=date(2026, 6, 1),
            run=run,
            structured_memo={"highlights": ["Generated highlight"]},
            model_name="generated-model",
            audience_visibility=["investor"],
        )

        self.assertEqual(draft.audience_visibility, ["investors"])

    def test_upsert_monthly_update_draft_without_replace_merges_prior_run_draft(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization = Organization.objects.create(name="Beta Inc.", domain="beta.com")
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        prior_run = create_startup_update_run(organization=organization, binding=binding)
        upsert_monthly_update_draft(
            organization=organization,
            month=date(2026, 5, 1),
            run=prior_run,
            structured_memo={"highlights": ["Stale alpha"]},
            model_name="prior-model",
        )
        prior_run.status = ContentFactoryRunStatus.COMPLETED
        prior_run.save(update_fields=["status", "updated_at"])

        fresh_run = create_startup_update_run(organization=organization, binding=binding)
        merged = upsert_monthly_update_draft(
            organization=organization,
            month=date(2026, 5, 1),
            run=fresh_run,
            structured_memo={"highlights": ["Fresh delta"]},
            model_name="fresh-model",
        )

        # Default behaviour (no force regenerate) still merges, preserving prior points.
        self.assertIn("Stale alpha", str(merged.structured_memo))
        self.assertIn("Fresh delta", str(merged.structured_memo))

    def test_email_draft_start_regenerates_completed_draft_without_publishing_or_discarding_it(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        connection = self._create_google_connection()
        organization = Organization.objects.get(domain='acme.com')
        UserStartupBinding.objects.create(user=self.user, organization=organization,
            google_connection=connection, role='founder', is_default_for_gmail=True)
        memo = {'highlights': ['Closed two new pilots'], 'lowlights': ['Hiring is still slow'],
            'asks': ['Customer intros'], '_month_sequence': 1}
        draft = MonthlyUpdateDraft.objects.create(organization=organization, month=date(2026, 3, 1),
            status='ready', structured_memo=memo, rendered_markdown='# March Update')
        with patch('vibe_raising.views.notify_valley_run_created', return_value=ValleyHarnessResult(
                ok=True, payload={'job_id': 'new-generation', 'status': 'queued'})) as notify:
            response = self.client.post('/api/v1/vibe-raising/email-draft/start/',
                {'targetMonth': '2026-03-01', 'updateId': draft.pk}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(response.data['state'], 'queued')
            self.assertEqual(response.data['updateId'], draft.pk)
            first_run = ContentFactoryRun.objects.get(run_id=response.data['runId'])
            self.assertEqual(first_run.run_request['update_id'], draft.pk)
            draft.refresh_from_db()
            self.assertEqual(draft.structured_memo, memo)
            self.assertIsNone(draft.published_at)
            first_run.status = ContentFactoryRunStatus.COMPLETED
            first_run.save(update_fields=['status'])
            notify.reset_mock()
            forced = self.client.post('/api/v1/vibe-raising/email-draft/start/',
                {'targetMonth': '2026-03-01', 'updateId': draft.pk, 'forceRegenerate': True}, format='json')
        self.assertEqual(forced.status_code, 201, forced.data)
        self.assertEqual(forced.data['updateId'], draft.pk)
        self.assertNotEqual(forced.data['runId'], first_run.run_id)
        self.assertEqual(ContentFactoryRun.objects.filter(workflow='startup_monthly_update').count(), 2)
        notify.assert_called_once_with(forced.data['runId'])

    def test_email_draft_start_refreshes_xero_metrics_when_regenerating_completed_draft(self):
        self.client.force_authenticate(user=self.user)
        self._create_founder_company()
        google_connection = self._create_google_connection()
        organization, _ = Organization.objects.get_or_create(
            domain="acme.com", defaults={"name": "Acme Inc."}
        )
        binding = UserStartupBinding.objects.create(
            user=self.user,
            organization=organization,
            google_connection=google_connection,
            role="founder",
            is_default_for_gmail=True,
        )
        ExternalServiceConnection.objects.create(
            user=self.user,
            organization=organization,
            provider=ExternalServiceProvider.XERO,
            external_account_id="tenant-123",
            account_label="Acme Xero",
            last_synced_at=timezone.now(),
        )
        run = create_startup_update_run(
            organization=organization,
            binding=binding,
        )
        run.status = ContentFactoryRunStatus.COMPLETED
        run.run_request = {
            **(run.run_request or {}),
            "input_sources": ["gmail", "xero"],
        }
        run.save(update_fields=["status", "run_request", "updated_at"])
        MonthlyUpdateDraft.objects.create(
            organization=organization,
            run=run,
            month=date(2026, 3, 1),
            status="ready",
            structured_memo={
                "highlights": ["Closed two new pilots"],
                "kpi_snapshot": [{"metric_key": "revenue", "label": "Revenue", "value": "$45,000"}],
            },
            rendered_markdown="# March Update",
        )

        with patch("startup_updates.services.publish_xero_metric_observations") as mock_publish, \
             patch("vibe_raising.views.notify_valley_run_created", return_value=ValleyHarnessResult(
                 ok=True, payload={"job_id": "refreshed-generation", "status": "queued"})) as notify:
            mock_publish.return_value = {"warnings": [], "published_metric_count": 0}
            response = self.client.post(
                "/api/v1/vibe-raising/email-draft/start/",
                {"inputSources": ["gmail", "xero"], "targetMonth": "2026-03-01"},
                format="json",
            )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["state"], "queued")
        self.assertNotEqual(response.data["runId"], run.run_id)
        notify.assert_called_once_with(response.data["runId"])
        self.assertEqual(ContentFactoryRun.objects.filter(workflow="startup_monthly_update").count(), 2)
        mock_publish.assert_not_called()
        queued = ContentFactoryRun.objects.get(run_id=response.data["runId"])
        self.assertEqual(queued.run_request["source_preflight_version"], 1)
        self.assertFalse(queued.run_request.get("source_preflight_complete", False))

    @patch("vibe_raising.views.notify_valley_run_created")
    def test_email_draft_start_merges_existing_startup_profile_context(self, notify):
        self.client.force_authenticate(user=self.user)
        _profile, _company = self._create_founder_company()
        organization = _company.organization
        organization.name = "Acme Legacy"
        organization.competitors = [{"name": "CompeteCo", "domain": "compete.co"}]
        organization.seed_keywords = ["workflow"]
        organization.save(update_fields=["name", "competitors", "seed_keywords"])
        OrganizationContentConfig.objects.create(
            organization=organization,
            brand_name="Acme AI",
            company_context="Acme AI automates operations for finance teams.",
        )
        StartupProfile.objects.create(
            organization=organization,
            company_aliases=["Manual Alias"],
            founder_names=["Existing Founder"],
            team_names=["Existing Founder"],
            notes="Manual note",
            stage="seed",
        )

        response = self.client.post(
            "/api/v1/vibe-raising/email-draft/start/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["state"], "queued")
        profile = StartupProfile.objects.get(organization=organization)
        organization.refresh_from_db()
        self.assertEqual(organization.name, "Acme Inc.")
        self.assertEqual(profile.stage, "seed")
        self.assertIn("Manual Alias", profile.company_aliases)
        self.assertIn("Acme Inc.", profile.company_aliases)
        self.assertIn("Acme AI", profile.company_aliases)
        self.assertIn("Founder User", profile.founder_names)
        self.assertIn("Founder User", profile.team_names)
        self.assertIn("CompeteCo", profile.competitor_names)
        self.assertIn("compete.co", profile.competitor_domains)
        self.assertIn("workflow", profile.positive_keywords)
        self.assertIn("Manual note", profile.notes)
        self.assertIn("Acme AI automates operations for finance teams.", profile.notes)

    def test_investor_gets_403_on_startup_update_endpoints(self):
        self.client.force_authenticate(user=self.user)
        VibeRaisingProfile.objects.create(
            user=self.user,
            role=VibeRaisingProfile.ROLE_INVESTOR,
            organization_name="Alpha Ventures",
        )

        bootstrap_response = self.client.post(
            "/api/v1/vibe-raising/startup-update/bootstrap/",
            {},
            format="json",
        )
        run_response = self.client.post(
            "/api/v1/vibe-raising/startup-update/run/",
            {},
            format="json",
        )
        status_response = self.client.get("/api/v1/vibe-raising/startup-update/status/")

        self.assertEqual(bootstrap_response.status_code, 403)
        self.assertEqual(run_response.status_code, 403)
        self.assertEqual(status_response.status_code, 403)


class MetricHistoryUnitTests(SimpleTestCase):
    def test_parse_metric_number_formats(self):
        cases = [
            ("AUD 13,684.16", 13684.16),
            ("$50k", 50000.0),
            ("$50K", 50000.0),
            ("1.2m", 1200000.0),
            ("$1.5b", 1500000000.0),
            ("2%", 2.0),
            ("18 months", 18.0),
            ("18m", 18000000.0),
            ("(5,000)", -5000.0),
            ("-$4,200", -4200.0),
            ("300+ matches", 300.0),
            ("MAP cohort", None),
            ("", None),
            (None, None),
        ]
        for text, expected in cases:
            self.assertEqual(parse_metric_number(None, text), expected, msg=repr(text))

    def test_parse_metric_number_prefers_value_number(self):
        self.assertEqual(parse_metric_number("13684.1600", "AUD 13,684.16"), 13684.16)
        self.assertEqual(parse_metric_number(Decimal("42.5"), "ignored"), 42.5)
        # Invalid value_number falls back to the display text.
        self.assertEqual(parse_metric_number("not-a-number", "AUD 100"), 100.0)

    def test_build_metric_history_orders_and_caps_months(self):
        months = [date(2024 + index // 12, index % 12 + 1, 1) for index in range(26)]
        pairs = [
            (month, {"kpi_snapshot": [{"metric_key": "revenue", "value": str(100 + index)}]})
            for index, month in enumerate(months)
        ]
        pairs.reverse()  # unsorted input: ensure ordering does not rely on caller

        history = build_metric_history(pairs)

        points = history["revenue"]["points"]
        self.assertEqual(len(points), 24)
        self.assertEqual(points[0]["month"], months[2].isoformat())
        self.assertEqual(points[0]["value"], 102.0)
        self.assertEqual(points[-1]["month"], months[25].isoformat())
        self.assertEqual([point["month"] for point in points], sorted(point["month"] for point in points))

    def test_build_metric_history_skips_junk_and_normalizes_keys(self):
        history = build_metric_history(
            [
                (
                    date(2026, 1, 1),
                    {
                        "kpi_snapshot": [
                            {"label": "Monthly Recurring Revenue", "value": "$10k"},
                            {"metric_key": "pilotCount", "value": "MAP cohort"},
                            {"metric_key": "revenue", "value": "1000"},
                            {"metric_key": "revenue", "value": "2000"},
                        ]
                    },
                ),
                (date(2026, 2, 1), {"kpi_snapshot": []}),
                (date(2026, 3, 1), None),
            ]
        )

        self.assertEqual(set(history), {"mrr", "revenue"})
        self.assertEqual(history["mrr"]["label"], "MRR")
        self.assertEqual(history["mrr"]["points"][0]["value"], 10000.0)
        # Last writer wins within a month, mirroring _extract_metrics.
        self.assertEqual(history["revenue"]["points"], [
            {"month": "2026-01-01", "value": 2000.0, "valueText": "2000"},
        ])

    def test_build_metric_history_unit_from_first_item_with_unit(self):
        history = build_metric_history(
            [
                (date(2026, 1, 1), {"kpi_snapshot": [{"metric_key": "revenue", "value": "100"}]}),
                (
                    date(2026, 2, 1),
                    {"kpi_snapshot": [{"metric_key": "revenue", "value": "AUD 200", "unit": "AUD"}]},
                ),
            ]
        )

        self.assertEqual(history["revenue"]["unit"], "AUD")
