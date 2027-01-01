"""Intake v1 contract tests, using synthetic addresses and no external services."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.db import close_old_connections, connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from content_factory.founder_journey_cohort import MARKER_KEY
from content_factory.models import OrganizationContentConfig
from core.models import User
from organizations.models import Organization
from startup_updates.models import MonthlyUpdateDraft, StartupProfile
from workflow_runs.models import ContentFactoryRun
from . import membership, startup_intake, startup_team, website_address, website_preflight
from .models import StartupMembership, VibeRaisingCompany, VibeRaisingProfile
from .services import PREVIOUS_OWNER_KEY

ROOT = "/api/v1/my-startup/"
COMPANIES = ROOT + "founder-tools/companies/"
TEAM = ROOT + "team/requests/"
FLAGS = dict(MY_STARTUP_INTAKE_ENABLED=True, MY_STARTUP_INTAKE_LOOKUP_ENABLED=True,
             MY_STARTUP_ONE_FIELD_START_ENABLED=True, MY_STARTUP_ONBOARDING_V3_ENABLED=True,
             MY_STARTUP_TEAM_ENABLED=True, MY_STARTUP_EMAIL_INVITES_ENABLED=False,
             MY_STARTUP_WEBSITE_PREFLIGHT_ENABLED=False, MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=False)
CREATE = dict(intakeVersion=1, createNew=True, firstProfile=True)
MANUAL = {**CREATE, "name": "  Lime & Co  ", "shortDescription": " We   grow\n citrus. "}
SITE = {**CREATE, "domain": "banksia.studio", "publicUrl": "https://www.Banksia.studio/Project?ref=xx#top"}


class ValidationTests(SimpleTestCase):
    def test_codepoints_after_trimming_and_collapsing_whitespace(self):
        for size in [1, 255]:
            for length in [3, 280]:
                with self.subTest(size=size, length=length):
                    name, sentence = "🍋" * size, "🍋" * (length - 2) + " x"
                    body = {**CREATE, "name": f" {name} ", "shortDescription": sentence.replace(" ", "\t \n")}
                    result, address = startup_intake.prepare(body, creating=True)
                    self.assertIsNone(address)
                    self.assertEqual((result["name"], result["shortDescription"]), (name, sentence))
        for key, bad in (("name", "   "), ("name", "a" * 256), ("shortDescription", "  ab "),
                         ("shortDescription", "z" * 281), ("shortDescription", True)):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                startup_intake.prepare({**MANUAL, key: bad}, creating=True)

    def test_address_preserves_only_origin_and_project(self):
        self.assertEqual(website_address.parse("http://WWW.Banksia.studio/Case?ad=1#top"),
                         website_address.Address("https://www.banksia.studio/Case", "banksia.studio"))
        self.assertEqual(website_address.parse("Banksia.studio/").url, "https://banksia.studio")
        self.assertEqual(website_address.parse("project.workers.dev/É").url, "https://project.workers.dev/%C3%89")
        for bad in ("who@example.com", "https://x:y@example.com/", "ftp://example.com", "https://localhost/",
                    "http://127.0.0.1", "[::1]", "internal.local", "example.com:8080", "example.com/%2e%2e/x",
                    "example.com/a%2fb", "example.com/%252f", "example.com\\@host.tld", "10.0.0.1.nip.io",
                    "linkedin.com/in/owner", "gmail.com", "example.com/path\nmore"):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                website_address.parse(bad)
        with self.assertRaises(ValidationError):
            website_address.submitted({**SITE, "domain": "different.studio"})

    def test_path_cannot_use_homepage_name_or_mutate_domain_cache(self):
        cached = {"check": {"outcome": "nxdomain"}, "suggestedName": "Another project",
                  "contentSystem": "wordpress", "builderName": "Wix", "notes": [{"code": "redirects"}]}
        result = website_preflight.for_address(cached, website_address.submitted(SITE))
        self.assertEqual((result["checkScope"], result["canUseAnyway"]), ("domain", True))
        self.assertNotEqual(result["suggestedName"], cached["suggestedName"])
        self.assertNotIn("publicUrl", cached)
        self.assertIsNone(result["contentSystem"])
        self.assertIsNone(result["builderName"])
        self.assertEqual([note["code"] for note in result["notes"]], ["domain_only"])
        self.assertEqual(cached["notes"], [{"code": "redirects"}])

    def test_unsupported_mixed_and_unkeyed_commands_cannot_use_legacy_fallback(self):
        for data, key in (({**MANUAL, "intakeVersion": 2}, "a"), ({**SITE, "companyId": str(uuid4())}, "a"),
                          (MANUAL, ""), ({**CREATE, "useAnyway": "yes"}, "a"),
                          ({"companyId": str(uuid4()), "intakeVersion": 1}, "a")):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                startup_intake.validate_request(SimpleNamespace(
                    data=data, query_params={}, headers={"Idempotency-Key": key}))


    def test_every_field_of_website_details_belongs_to_its_save(self):
        from content_factory.startup_intake import DETAIL_FIELDS
        from .serializers import FounderCompanyUpsertSerializer

        elsewhere = {"companyId", "createNew", "confirmDomainChange", "confirmProfile", "domain", "audienceVisibility"}
        self.assertEqual(set(FounderCompanyUpsertSerializer().fields) - elsewhere, DETAIL_FIELDS)


def _client(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


class IntakeCases:
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        for name in ("founder_tools.services.reconcile_user_slack_id_from_email",
                     "founder_tools.views.queue_domain_claim_alert", "founder_tools.startup_team._notify"):
            patcher = patch(name)
            patcher.start()
            self.addCleanup(patcher.stop)
        wake = patch("content_factory.startup_intake_lookup.wake")
        self.wake = wake.start()
        self.addCleanup(wake.stop)
        self.owner = User.objects.create_user(email="founder@member.test", first_name="Ada",
                                             email_verified_at=timezone.now())
        self.person = User.objects.create_user(email="other@member.test", email_verified_at=timezone.now())
        self.client = _client(self.owner)
        self.other = _client(self.person)

    def post(self, body, key, status=201, *, via=None):
        response = (via or self.client).post(COMPANIES, body, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def company(self, body=SITE, key="site"):
        return VibeRaisingCompany.objects.get(pk=self.post(body, key)["id"])

    def read(self, company):
        response = self.client.get(ROOT + "vibe-marketing/autofill/", dict(review=1, companyId=company.pk))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def edit(self, company, **fields):
        state = self.read(company)
        return dict(companyId=str(company.pk), name=company.name, intakeVersion=1,
                    expectedProfileRevision=state["profileRevision"],
                    expectedWebsiteRevision=state["websiteRevision"], **fields)

    def recover(self, key, *, via=None):
        return (via or self.client).get(COMPANIES + "?attempt=1", HTTP_IDEMPOTENCY_KEY=key).data


@override_settings(**FLAGS)
class IntakeTests(IntakeCases, TestCase):
    def test_account_cookie_admission_matching_origin_and_revoked_replay(self):
        from community_chat.account_cookies import ACCESS_COOKIE
        from community_chat.account_sessions import issue_account_session, revoke_account_session
        from community_chat.models import CommunityMemberProfile

        origin = "https://chat.fixture.test"
        member = CommunityMemberProfile.objects.create(user=self.owner, status="incomplete")
        grant = issue_account_session(self.owner, SimpleNamespace(
            client_id="web", device_name="Test browser", platform="web", public_key=uuid4().hex * 2,
            installation_id=str(uuid4()), origin=origin))
        browser = APIClient()
        browser.cookies[ACCESS_COOKIE] = grant.access_token
        browser.credentials(HTTP_ORIGIN=origin)
        with override_settings(COMMUNITY_CHAT_ALLOWED_ORIGINS=[origin]):
            for status in ("incomplete", "suspended", "rejected", "pending_review"):
                member.status = status
                member.save()
                for enabled in (False, True):
                    with override_settings(MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=enabled):
                        if enabled and status == "pending_review":
                            self.assertEqual(browser.get(COMPANIES).status_code, 200)
                        else:
                            self.post(MANUAL, "admission", 403, via=browser)
            member.status = "approved"
            member.save()
            browser.credentials(HTTP_ORIGIN="https://different.fixture.test")
            self.post(MANUAL, "admission", 401, via=browser)
            self.assertFalse(VibeRaisingCompany.objects.exists())
            browser.credentials(HTTP_ORIGIN=origin)
            self.post(MANUAL, "admission", via=browser)
            revoke_account_session(grant.refresh_token)
            self.post(MANUAL, "admission", 401, via=browser)
            self.assertEqual(VibeRaisingCompany.objects.count(), 1)

    def test_manual_save_atomic_seed_confirm_and_profile_projection(self):
        with self.captureOnCommitCallbacks(execute=True):
            first = self.post(MANUAL, "manual")
        self.assertIsNone(first["organizationDomain"])
        self.assertNotIn(".invalid", str(first))
        self.assertNotIn(".invalid", str(self.client.get(ROOT + "founder-tools/profile/").data))
        self.assertEqual((first["publicUrl"], first["websiteRevision"]), ("", 0))
        company = VibeRaisingCompany.objects.get(pk=first["id"])
        self.assertEqual(company.name, "Lime & Co")
        self.assertTrue(self.read(company)["confirmed"])
        self.assertEqual(StartupProfile.objects.get().short_description, "We grow citrus.")
        self.assertEqual(StartupMembership.objects.get().company, company)
        self.assertEqual(self.client.get(ROOT + "founder-tools/profile/").data["startupIntake"]["version"], 1)
        self.assertNotIn("createReceipt", str(self.client.get(COMPANIES).data))
        self.wake.assert_not_called()

    def test_replay_before_probe_after_cache_reset_and_prior_marker(self):
        org = Organization.objects.create(name="Old", domain="banksia.studio")
        marker = {"version": 1, "cohort": "legacy"}
        OrganizationContentConfig.objects.create(organization=org, pillar_strategy={
            MARKER_KEY: marker, PREVIOUS_OWNER_KEY: {"user_id": self.owner.pk}})
        with self.captureOnCommitCallbacks(execute=True):
            first = self.post(SITE, "site")
        self.assertEqual(first["publicUrl"], "https://www.banksia.studio/Project")
        cache.clear()
        with patch("founder_tools.one_field_start.check_website", side_effect=AssertionError):
            self.assertEqual(self.post(SITE, "site", 200)["id"], first["id"])
            self.assertEqual(self.post(MANUAL, "site", 409)["reason"], "idempotency_conflict")
        self.wake.assert_called_once()
        self.assertEqual(self.recover("site"), {"status": "created", "companyId": first["id"]})
        self.assertEqual(self.recover("site", via=self.other), {"status": "unknown"})
        config = OrganizationContentConfig.objects.get(organization=org)
        self.assertEqual(config.pillar_strategy[MARKER_KEY], marker)
        config.pillar_strategy["startup_profile_details"]["createReceipt"]["at"] = (
            timezone.now() - timedelta(hours=25)).isoformat()
        config.save()
        self.assertEqual(self.post(SITE, "site", 409)["reason"], "attempt_expired")
        self.assertEqual(self.recover("site"), {"status": "expired"})

    def test_rollback_hidden_workspace_promotion_and_capability_rollback(self):
        profile = VibeRaisingProfile.objects.create(user=self.owner, role="founder")
        org = Organization.objects.create(name="Draft", domain="banksia.studio")
        draft = VibeRaisingCompany.objects.create(profile=profile, organization=org, domain=org.domain, name="Draft")
        OrganizationContentConfig.objects.create(organization=org,
            pillar_strategy={"startup_profile_details": {"researchDraft": True}})
        with patch("content_factory.startup_intake.begin", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.post(SITE, "one")
        self.assertEqual(self.recover("one"), {"status": "unknown"})
        self.assertFalse(StartupMembership.objects.exists())
        self.assertEqual(self.client.get(COMPANIES).data, [])
        self.assertEqual(self.post(SITE, "one")["id"], str(draft.pk))
        with override_settings(MY_STARTUP_ONE_FIELD_START_ENABLED=False):
            self.assertNotIn("startupIntake", self.client.get(ROOT + "founder-tools/profile/").data)
            self.post(MANUAL, "two", 409)
            self.assertEqual(self.recover("one")["companyId"], str(draft.pk))
            self.assertEqual(self.post(SITE, "one", 200)["id"], str(draft.pk))
        self.assertEqual(VibeRaisingCompany.objects.count(), 1)

    def test_private_pulse_first_attachment_keeps_identity_and_access(self):
        company = self.company(MANUAL)
        pulse = "/api/v1/vibe-raising/"
        scope = {"companyId": str(company.pk)}
        result = self.client.post(pulse + "updates/", {
            **scope, "month": "June", "year": 2026, "saveMode": "draft",
            "audienceVisibility": ["just_me"], "highlights": "Trying blueberry lemonade.",
        }, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        drafts = self.client.get(pulse + "drafts/", scope).data["drafts"]
        self.assertEqual(len(drafts), 1)
        draft = MonthlyUpdateDraft.objects.get()
        before = (company.organization_id, company.organization.domain, StartupMembership.objects.get().pk,
                  draft.current_revision_id)
        body = self.edit(company, publicUrl=SITE["publicUrl"])
        self.post(body, "attach", 200)
        self.post(body, "attach", 200)
        company.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual((company.organization_id, company.organization.domain, StartupMembership.objects.get().pk,
                          draft.current_revision_id), before)
        self.assertFalse(company.domain)
        self.assertEqual((draft.organization_id, draft.audience_visibility), (before[0], ["just_me"]))
        self.assertEqual(self.client.get(pulse + "drafts/", scope).data["drafts"], drafts)
        self.assertEqual(self.client.get(pulse + "updates/", scope).data["updates"], [])
        bootstrap = self.client.get(ROOT + "founder-tools/bootstrap/", scope)
        self.assertEqual(bootstrap.status_code, 200)
        self.assertNotIn(".invalid", str(bootstrap.data))
        self.assertEqual(self.read(company)["publicUrl"], "https://www.banksia.studio/Project")
        self.assertEqual(self.read(company)["websiteRevision"], 1)
        self.assertEqual(self.post(SITE, "duplicate", 409)["match"], "domain")

    def test_callback_before_dispatch_reply_cannot_attach_to_a_new_claimant(self):
        from content_factory.service_views import _apply_run_snapshot

        company = self.company(MANUAL)
        MonthlyUpdateDraft.objects.create(organization=company.organization, month=timezone.now().date(),
                                          title="Private", audience_visibility=["just_me"])
        self.post(self.edit(company, publicUrl=SITE["publicUrl"]), "attach", 200)
        state = self.read(company)
        config = OrganizationContentConfig.objects.get(organization=company.organization)
        config.pillar_strategy["founder_first_profile"]["lookup"]["deliveries"] = 1
        config.save()
        Organization.objects.create(domain=SITE["domain"], name="New claimant")
        request = {
            "domain": SITE["domain"], "intake_lookup_id": state["lookupId"],
            "client_request_id": f"first-profile:{state['lookupId']}:0",
            "public_url": state["publicUrl"], "website_revision": state["websiteRevision"],
        }

        def callback(payload, status="running", run_id="remote"):
            return _apply_run_snapshot(run_id, dict(workflow="startup_autofill", status=status,
                                                    domain=SITE["domain"], run_request=payload))

        self.assertEqual(callback(request).status_code, 201)
        self.assertEqual(callback({}).status_code, 200)
        self.assertEqual(callback(request, run_id="other").status_code, 409)
        self.assertEqual(callback({"company_id": str(uuid4())}).status_code, 409)
        self.assertEqual(callback({"website_revision": 5}).status_code, 409)
        with patch("content_factory.startup_first_profile.apply_on_poll") as apply_on_poll:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(callback(request, "completed").status_code, 200)
            apply_on_poll.assert_called_once()
        run = ContentFactoryRun.objects.get()
        self.assertEqual(run.organization_id, company.organization_id)
        self.assertEqual(run.domain, company.organization.domain)
        self.assertEqual(run.run_request["company_id"], str(company.pk))
        self.assertEqual(run.run_request["public_url"], state["publicUrl"])
        self.post(self.edit(company, publicUrl="https://new.studio/Other"), "move", 200)
        self.assertEqual(callback(request, "completed").status_code, 409)
        self.assertEqual(ContentFactoryRun.objects.count(), 1)

    def test_allow_only_provisional_research_and_keep_stale_revision_out(self):
        company = self.company()
        request = {"research_depth": "first_profile", "draft_mode": True}
        run = ContentFactoryRun.objects.create(organization=company.organization, workflow="startup_autofill",
                                              run_id=str(uuid4()), domain=company.domain, run_request=request)
        before = self.edit(company, publicUrl="https://www.banksia.studio/Path")
        self.post(before, "change", 200)
        self.assertEqual(self.post(before, "stale", 409)["reason"], "stale_website")
        self.assertEqual(self.read(company)["websiteRevision"], 2)
        self.post(self.edit(company, publicUrl="https://new.studio/Path"), "host", 200)
        company.refresh_from_db()
        self.assertEqual((company.organization.domain, company.organization_id), ("new.studio", run.organization_id))
        run.workflow = "article_generation"
        run.save()
        response = self.post(self.edit(company, publicUrl="https://new.studio/test"), "blocked", 409)
        self.assertFalse(response["canConfirm"])
        self.assertEqual(self.read(company)["publicUrl"], "https://new.studio/Path")

    def test_website_details_saves_what_was_typed_alone_or_with_a_new_address(self):
        company = self.company()
        before = self.read(company)
        typed = self.edit(company, location="Ballarat", stage="Seed", targetAudience="Home gardeners",
                          founderProfiles=[{"name": "Ada"}])
        self.assertEqual(self.post(typed, "typed", 200)["location"], "Ballarat")
        after = self.read(company)
        self.assertEqual(after["fields"]["targetAudience"], "Home gardeners")
        self.assertEqual((after["publicUrl"], after["websiteRevision"], after["confirmed"]),
                         (before["publicUrl"], before["websiteRevision"], False))
        self.assertEqual(self.post({**typed, "location": "Bendigo"}, "typed", 409)["reason"], "idempotency_conflict")
        self.assertEqual(self.post({**typed, "location": "Bendigo"}, "late", 409)["reason"], "stale_profile")
        self.post(typed, "typed", 200)
        both = self.edit(company, domain="banksia.studio", publicUrl="https://www.banksia.studio/Shop", location="Bendigo")
        self.assertEqual(self.post(both, "both", 200)["location"], "Bendigo")
        moved = self.read(company)
        self.assertEqual((moved["publicUrl"], moved["websiteRevision"]), ("https://www.banksia.studio/Shop", 2))
        for key, value in (("audienceVisibility", ["just_me"]), ("researchReview", {"acceptedFields": ["name"]}),
                           ("domain", "banksia.studio"), ("surprise", "x")):
            with self.subTest(key=key):
                refused = self.post(self.edit(company, location="Geelong", **{key: value}), key, 400)
                self.assertEqual(refused["reason"], "invalid_review")
        self.assertEqual(self.read(company), moved)

    def test_a_teammate_saves_details_and_only_the_owner_moves_the_website_or_confirms(self):
        company = self.company()
        startup_team._admit_shared(company, self.person, source="request", actor=self.owner, now=timezone.now())
        self.assertEqual(self.post(self.edit(company, location="Ballarat"), "mate", 200, via=self.other)["location"],
                         "Ballarat")
        for key, value in (("publicUrl", "https://www.banksia.studio/Shop"), ("confirmProfile", True)):
            with self.subTest(key=key):
                refused = self.post(self.edit(company, **{key: value}), key, 403, via=self.other)
                self.assertEqual(refused["reason"], "owner_required")

    def test_candidates_access_rechecked_after_removal(self):
        company = self.company()
        startup_team._admit_shared(company, self.person, source="request", actor=self.owner, now=timezone.now())
        conflict = self.post({**SITE, "notDuplicate": True}, "not-mine", 409, via=self.other)
        self.assertEqual(conflict["companyId"], str(company.pk))
        self.assertFalse(conflict["canAddAnyway"])
        creator = StartupMembership.objects.get(company=company, user=self.owner)
        startup_team.update_member(organization=company.organization, user=self.person, member_id=creator.pk, remove=True)
        self.post(SITE, "site", 403)
        self.assertEqual(self.recover("site"), {"status": "unknown"})
        self.assertNotIn("companyId", self.post(SITE, "more", 409))

    def test_multiple_name_matches_and_new_key_override(self):
        first = self.post(MANUAL, "press")
        alternative = {**MANUAL, "name": "LimeCo"}
        self.assertTrue(self.post(alternative, "conflict", 409)["canAddAnyway"])
        second = self.post({**alternative, "notDuplicate": True}, "fresh")
        response = self.post(alternative, "choose", 409)
        self.assertNotIn("companyId", response)
        self.assertEqual({row["companyId"] for row in response["candidates"]}, {first["id"], second["id"]})

    def test_reference_policy_and_requester_only_recovery(self):
        company = self.company()
        denied = self.post(SITE, "claim", 409, via=self.other)
        ref = denied["joinReference"]
        self.assertNotIn(self.owner.email, str(denied))
        self.assertNotIn(str(company.pk), str(denied))
        company.email_invites_enabled = True
        company.save()
        self.assertNotIn("joinReference", self.post(SITE, "again", 409, via=self.other))
        self.assertEqual(self.other.post(TEAM, {"joinReference": ref}).status_code, 409)
        company.email_invites_enabled = False
        company.save()
        with override_settings(MY_STARTUP_TEAM_ENABLED=False):
            self.assertNotIn("joinReference", self.post(SITE, "off", 409, via=self.other))
        for status in ("requested", "already_requested"):
            self.assertEqual(self.other.post(TEAM, {"joinReference": ref}).data["status"], status)
        self.assertEqual(self.client.get(TEAM).data["requests"], [])
        row, = self.other.get(TEAM).data["requests"]
        self.assertEqual(set(row), {"requestId", "status"})
        self.assertEqual(startup_team.requested_teams(self.person, now=timezone.now() + timedelta(days=9))[0]["status"],
                         "expired")
        startup_team.decide_request(organization=company.organization, user=self.owner, request_id=row["requestId"],
                                    decision="approve")
        self.assertEqual(self.other.get(TEAM).data["requests"][0],
                         {**row, "status": "joined", "companyId": str(company.pk)})


@skipUnless(connection.vendor == "postgresql", "Requires real row locks.")
@override_settings(**FLAGS)
class ConcurrentIntakeTests(IntakeCases, TransactionTestCase):
    def test_concurrent_tabs_without_cache_create_once(self):
        def submit():
            close_old_connections()
            try:
                return _client(self.owner).post(COMPANIES, SITE, format="json", HTTP_IDEMPOTENCY_KEY="both")
            finally:
                connections.close_all()

        with patch("founder_tools.one_field_start.acquire_create_lock", return_value=True), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertEqual(sorted(response.status_code for response in results), [200, 201])
        self.assertEqual(len({response.data["id"] for response in results}), 1)
        self.assertEqual((VibeRaisingCompany.objects.count(), StartupMembership.objects.count()), (1, 1))
        self.wake.assert_called_once()
