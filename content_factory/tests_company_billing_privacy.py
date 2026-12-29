"""RD-26. Account-scoped billing projections and legacy article and search responses."""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.models import CommunityMemberProfile
from founder_tools.models import StartupMembership, VibeRaisingCompany
from integrations.services import article_generation
from roo.models import Ledger
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStep

from . import content_first_article as cards
from . import vibe_marketing_views as views
from .billing import mask_billing_email
from .dispatch_models import ContentFactoryDispatchOutbox
from .founder_journey_contract import FounderContractMismatch, _schema, _validate
from .self_heal_testing import make_run
from .tests_content_first_article import CardFixture
from .tests_paid_article_http_replay import actual_admission, actual_balance, authenticated_client


ROOT = "/api/v1/my-startup/vibe-marketing/"
PRIVATE = "&billing_privacy=1"


class CompanyBillingPrivacyTests(CardFixture, TransactionTestCase):
    """Exercise the HTTP adapters with named synthetic roles and the real local ledger."""

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=False,
            MY_STARTUP_TEAM_ENABLED=True, ARTICLES_REQUIRE_CONNECTED_WEBSITE=False,
            ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=False))
        self.enterContext(patch.object(views, "_validate_article_start_admission", side_effect=actual_admission))
        self.enterContext(patch.object(views, "_roo_points_balance_for_user", side_effect=actual_balance))
        self.enterContext(patch.object(views, "charge_content_factory_request_for_user",
            side_effect=article_generation.charge_content_factory_request_for_user))
        self.payer = self.make_org(email="sponsor@private-payer.example.test").owner
        self.client = authenticated_client(self.owner)
        self.scope = f"?company_id={self.company.pk}"
        self.endpoint = ROOT + "company-billing/" + self.scope

    def fund(self, user, amount):
        PointsService.credit_purchased_topup(user=user, delta=amount, description="Synthetic",
            idempotency_key=f"rd26-{user.pk}-{amount}")

    def choose_payer(self, user):
        self.org.billing_user = user
        self.org.save(update_fields=["billing_user"])

    def legacy(self):
        VibeRaisingCompany.objects.create(profile=self.payer.vibe_raising_profile,
            organization=self.org, domain=self.org.domain, name=self.company.name)
        self.choose_payer(self.payer)

    def shared(self):
        self.company.membership_policy = VibeRaisingCompany.SHARED_ACCESS
        self.company.save(update_fields=["membership_policy"])
        for user in (self.owner, self.payer):
            StartupMembership.objects.create(company=self.company, user=user, source="test", joined_at=timezone.now())
        self.choose_payer(self.payer)

    def no_payer(self, data):
        text = json.dumps(data, default=str)
        self.assertNotIn("@private-payer.example.test", text)
        self.assertNotRegex(text, r"\b73519\b")

    def valid(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        definitions = _schema()["$defs"]
        _validate(response.data, definitions["FounderCompanyBillingResponse"], definitions)
        return response.data["companyBilling"]

    def no_work(self):
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
        self.assertFalse(ContentFactoryDispatchOutbox.objects.exists())
        self.assertFalse(ContentFactoryRun.objects.exists())
        self.remote_submit.assert_not_called()

    def test_self_opt_in_and_out_keep_the_legacy_integer_and_account(self):
        self.fund(self.owner, 19)
        old = self.valid(self.client.get(self.endpoint))
        updated = self.valid(self.client.get(self.endpoint + PRIVATE))
        self.assertEqual(old, updated)
        self.assertEqual((old["balance"], old["billingFounderIsYou"], old["companyBillingEnabled"]), (19, True, False))
        self.assertEqual(old["billingAccount"], mask_billing_email(self.owner.email))
        for enabled in (True, False):
            reply = self.client.post(self.endpoint + PRIVATE, {"opt_in": enabled}, format="json")
            changed = self.valid(reply)
            self.assertEqual(changed, {**old, "companyBillingEnabled": enabled})
            self.assertEqual(changed, self.valid(self.client.get(self.endpoint)))
        self.no_work()

    def test_legacy_owner_sees_affordability_only_even_when_another_founder_has_points(self):
        self.legacy()
        self.fund(self.payer, 73519)
        for endpoint in (self.endpoint, self.endpoint.replace("company-billing/", "company-billing")):
            row = self.valid(self.client.get(endpoint + PRIVATE))
            self.no_payer(row)
            self.assertIsNone(row["balance"])
            self.assertEqual(row["billingAccount"], "Company points")
            self.assertTrue(row["canGenerate"])
            self.assertFalse(row["otherFounderHasPoints"])
        self.no_work()

    def test_journey_never_asks_the_wrong_account_for_points_and_first_article_checks_again(self):
        self.legacy()
        self.fund(self.owner, 2)
        self.fund(self.payer, 7)
        home = self.client.get("/api/v1/my-startup/journey/" + self.scope)
        self.assertEqual(home.status_code, 200, home.data)
        self.assertIsNone(home.data["action"])
        self.assertEqual(home.data["next"]["kind"], "write_article")
        self.assertNotIn("You have", str(home.data))
        self.no_payer(home.data)
        card = self.client.get("/api/v1/my-startup/first-article/" + self.scope)
        self.assertEqual(card.status_code, 200, card.data)
        self.assertEqual(card.data["balancePoints"], 2)
        self.no_payer(card.data)
        reply = self.client.post("/api/v1/my-startup/first-article/start/" + self.scope,
            {"topicId": card.data["topic"]["id"], "expectedCostPoints": 12}, format="json")
        self.assertEqual(reply.status_code, 409, reply.data)
        self.assertEqual(reply.data["code"], "company_billing_insufficient_points")
        self.assertNotIn("7", str(reply.data))
        self.no_work()

    def test_limited_frozen_and_unconfirmed_members_cannot_access_billing_or_spend(self):
        self.legacy()
        self.fund(self.payer, 73519)
        member = self.make_org().owner
        self.client = authenticated_client(member)
        for state, frozen, billing in (("active", False, False), ("active", True, True), ("unconfirmed", False, True)):
            self.store(startup_team={"version": 1, "owner_user_id": self.owner.pk, "frozen": frozen,
                "members": [{"memberId": "legacy", "user_id": member.pk, "state": state,
                             "rights": {"billing": billing, "publish": False}}], "requests": [], "invite": None})
            with self.subTest(state=state, frozen=frozen, billing=billing):
                for reply in (self.client.get(self.endpoint + PRIVATE),
                              self.client.post(self.endpoint + PRIVATE, {"opt_in": True}, format="json"),
                              self.article()):
                    self.assertIn(reply.status_code, (403, 404), reply.data)
                    self.no_payer(reply.data)
                self.no_work()

    def test_shared_payer_only_sees_their_own_balance(self):
        self.shared()
        self.fund(self.owner, 30)
        low = self.valid(self.client.get(self.endpoint + PRIVATE))
        self.assertEqual((low["articlePoints"], low["canGenerate"], low["billingFounderIsYou"]), (12, False, False))
        self.assertIsNone(low["balance"])
        self.no_payer(low)
        self.fund(self.payer, 73519)
        high = self.valid(self.client.get(self.endpoint + PRIVATE))
        self.assertEqual(high, {**low, "canGenerate": True})
        self.no_payer(high)
        payer = self.valid(authenticated_client(self.payer).get(self.endpoint))
        self.assertEqual((payer["balance"], payer["billingFounderIsYou"]), (73519, True))
        self.assertEqual(payer["billingAccount"], mask_billing_email(self.payer.email))
        blocked = self.client.post(self.endpoint + PRIVATE, {"opt_in": True}, format="json")
        self.assertEqual((blocked.status_code, blocked.data["code"]), (409, "billing_founder_already_set"))
        self.no_payer(blocked.data)
        self.no_work()

    def test_old_clients_never_receive_a_fake_number_or_another_wallet(self):
        self.shared()
        self.fund(self.payer, 73519)
        raw = APIClient()
        raw.force_authenticate(user=self.owner)
        for client, url in ((self.client, self.endpoint),
                            (raw, "/api/v1/vibe-marketing/company-billing/" + self.scope)):
            for query in ("", "&billing_privacy=0", "&billing_privacy=true", PRIVATE + PRIVATE):
                with self.subTest(url=url, query=query), patch.object(PointsService, "get_balance") as read:
                    reply = client.get(url + query)
                    self.assertEqual(reply.status_code, 409)
                    self.assertEqual(reply.data["code"], "company_billing_private")
                    self.assertEqual(set(reply.data), {"detail", "code"})
                    self.assertEqual(reply["Cache-Control"], "private, no-store")
                    self.no_payer(reply.data)
                    read.assert_not_called()
            self.no_payer(self.valid(client.get(url + PRIVATE)))
        self.no_work()

    def test_schema_rejects_mislabeled_and_partially_redacted_summaries(self):
        self.shared()
        other = self.valid(self.client.get(self.endpoint + PRIVATE))
        defs = _schema()["$defs"]
        for changes in ({"balance": 73519}, {"balance": 0}, {"billingAccount": mask_billing_email(self.payer.email)},
                        {"otherFounderHasPoints": True}, {"billingFounderIsYou": True},
                        {"companyBillingEnabled": False}, {"payerEmail": self.payer.email}):
            with self.subTest(fields=list(changes)), self.assertRaises(FounderContractMismatch):
                _validate({**other, **changes}, defs["FounderCompanyBilling"], defs)

    def test_missing_account_data_cannot_be_presented_as_zero(self):
        for value in (None, "73519", True, -1):
            with patch.object(PointsService, "get_balance", return_value={"digital_service_balance_microroo": value}):
                reply = self.client.get(self.endpoint + PRIVATE)
                self.assertEqual(reply.status_code, 503)
                self.assertEqual(set(reply.data), {"detail"})
                self.no_payer(reply.data)
        self.no_work()

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_free_article_needs_no_private_wallet_lookup(self):
        self.shared()
        with patch.object(PointsService, "get_balance") as read:
            summary = self.valid(self.client.get(self.endpoint + PRIVATE))
            read.assert_not_called()
        self.assertEqual((summary["balance"], summary["articlePoints"], summary["canGenerate"]), (None, 0, True))
        self.no_work()

    def test_normal_topic_text_and_source_diagnostics_survive_the_wallet_filter(self):
        from .run_billing_privacy import public_run_payload
        clean = {"message": "You have 4 new topics.", "warnings": ["Balance the evidence."],
                 "diagnostics": {"usable_source_count": 0, "minimum_usable_sources": 3},
                 "result": {"title": "Work-life balance", "reader": "Meet us at info@example.test"}}
        self.assertEqual(public_run_payload(clean), clean)

    def test_removed_or_disabled_billing_founder_never_uses_a_personal_fallback(self):
        self.shared()
        self.fund(self.owner, 20)
        self.payer.is_active = False
        self.payer.save(update_fields=["is_active"])
        for removed in (False, True):
            if removed:
                self.payer.is_active = True
                self.payer.save(update_fields=["is_active"])
                StartupMembership.objects.filter(company=self.company, user=self.payer).update(removed_at=timezone.now())
            with patch.object(PointsService, "get_balance") as read:
                reply = self.client.get(self.endpoint + PRIVATE)
                self.assertEqual((reply.status_code, reply.data["code"]), (409, "company_billing_founder_unavailable"))
                self.no_payer(reply.data)
                read.assert_not_called()
        self.no_work()

    def test_pending_removed_and_foreign_readers_cannot_override_access_with_a_query(self):
        self.shared()
        self.fund(self.payer, 73519)
        stranger = authenticated_client(self.make_org().owner)
        self.assertEqual(stranger.get(self.endpoint + PRIVATE).status_code, 404)
        CommunityMemberProfile.objects.filter(user=self.owner).update(status=CommunityMemberProfile.Status.PENDING)
        with override_settings(MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=True):
            self.assertEqual(self.client.get(self.endpoint + PRIVATE).status_code, 403)
        CommunityMemberProfile.objects.filter(user=self.owner).update(status=CommunityMemberProfile.Status.APPROVED)
        StartupMembership.objects.filter(company=self.company, user=self.owner).update(removed_at=timezone.now())
        self.assertEqual(self.client.get(self.endpoint + PRIVATE).status_code, 404)
        self.no_work()

    def article(self):
        context = SimpleNamespace(organization=self.org, company=self.company, profile=self.company.profile)
        press = cards.parse_press({"customTopic": "Herbs in the shade", "expectedCostPoints": 12})
        prepared = cards._prepare(context, press, self.config)
        brief = cards._approve(context, self.owner, self.config, prepared)
        data = cards._start_data(prepared["topic"], brief, client_request_id="rd26-article", expected=12)
        return self.client.post(ROOT + "article/" + self.scope, {**data, "costConfirmed": True},
                                format="json", HTTP_IDEMPOTENCY_KEY="rd26-article")

    def test_company_refusal_cannot_offer_a_personal_top_up(self):
        self.shared()
        self.fund(self.owner, 19)
        self.fund(self.payer, 7)
        with patch.object(article_generation, "_content_factory_balance_for_user",
                          side_effect=AssertionError("Read a private balance during refusal")):
            reply = self.article()
        self.assertEqual(reply.status_code, 409, reply.data)
        self.assertEqual(set(reply.data), {"code", "detail", "articleError"})
        self.assertEqual(reply.data["code"], "company_billing_insufficient_points")
        self.assertTrue(cards._passthrough(reply))
        failure = reply.data["articleError"]["failure"]
        self.assertEqual(failure["code"], reply.data["code"])
        self.assertIsNone(failure["copy"]["button"])
        self.assertNotIn("7", str(reply.data))
        self.no_payer(reply.data)
        self.no_work()

    def test_personal_article_and_research_keep_personal_402(self):
        self.fund(self.owner, 3)
        article = self.article()
        self.assertEqual((article.status_code, article.data["current_balance"]), (402, 3))
        self.assertEqual(article.data["billing_account"], mask_billing_email(self.owner.email))
        self.shared()
        self.fund(self.payer, 73519)
        research = self.client.post(ROOT + "discovery/" + self.scope,
            {"requestedTopicCount": 4, "expectedCostPoints": 4, "clientRequestId": "rd26-research"}, format="json")
        self.assertEqual(research.status_code, 402, research.data)
        self.assertEqual((research.data["current_balance"], research.data["shortfall_points"]), (3, 7))
        self.no_payer(research.data)
        self.no_work()

    def test_private_wallet_never_enters_an_article_dispatch_or_public_run(self):
        self.shared()
        self.fund(self.payer, 73519)
        reply = self.article()
        self.assertEqual(reply.status_code, 202, reply.data)
        self.assertEqual(Ledger.objects.get(kind="SPEND").user_id, self.payer.pk)
        run = ContentFactoryRun.objects.get()
        for data in (self.card_submissions[0], ContentFactoryDispatchOutbox.objects.get().payload["request"], run.run_request):
            self.assertNotIn("roo_points_balance", data)
            self.assertEqual(data["roo_points_billing_user_id"], self.payer.pk)
            self.assertEqual(data["roo_points_requested_by_user_id"], self.owner.pk)
        self.no_payer(views._serialize_run(run))

    def test_cancellation_conflicts_do_not_echo_worker_wallets(self):
        context = SimpleNamespace(organization=self.org)
        raw = {"message": "You have 73519.", "billing_account": self.payer.email, "current_balance": 73519}
        for workflow, request, error in (("article_generation", {"saved_article": True}, str(raw)),
                                         ("island_refresh", {"island_research_brief": {"subject": "Herbs"}}, raw)):
            run = SimpleNamespace(run_id="rd26", workflow=workflow, status="running", run_request=request)
            with patch.object(views, "_call_content_factory_run_action",
                              return_value={"content_factory_status_code": 409, "error": error}):
                response = views.cancel_run(user=self.owner, context=context, run=run, data={})
            self.assertEqual(response.status_code, 409)
            self.assertIn("detail", response.data)
            self.no_payer(response.data)
            self.assertEqual(run.status, "running")
        self.no_work()

    def test_historical_worker_billing_error_is_private_in_bootstrap_runs_and_diagnostics(self):
        self.shared()
        raw = {"error_code": "INSUFFICIENT_ROO_POINTS", "current_balance": 73519,
               "billing_account": mask_billing_email(self.payer.email), "shortfallPoints": 73519,
               "message": "You have 73519."}
        result = views._blocked_worker_payload(workflow="auto_discovery", detail=str(raw), status_code=402,
                                               response_payload={"detail": raw})
        result.update(error_code=raw["error_code"], latestControlResponse={"result": {
            "billingEmail": self.payer.email, "currentBalance": 73519, "roo_points_balance": 73519}},
            warnings=[raw["message"]], blocking_reason=str(raw))
        original = deepcopy(result)
        run = make_run(self.org, workflow="auto_discovery", status="blocked", result=result,
                       run_request={"roo_points_billing_status": "charged", "roo_points_balance": 73519})
        run.error = str(raw)
        run.domain = self.org.domain
        run.save(update_fields=["error", "domain"])
        ContentFactoryRunStep.objects.create(run=run, step_key="research", error=str(raw),
            message=raw["message"], artifacts=[raw])
        for mode in ("summary", "full", "status"):
            shown = views._serialize_run(run, mode=mode)
            self.assertEqual(shown["errorCode"], "INSUFFICIENT_ROO_POINTS")
            self.assertEqual(shown["billingStatus"], "charged")
            self.no_payer(shown)
        self.no_payer(views._run_start_payload(run))
        self.no_payer(views._autofill_start_payload(run))
        with patch.object(views, "google_baseline_connection_status", return_value={}), \
                patch.object(views, "_google_baseline_connect_url", return_value=""), \
                patch.object(views, "_call_content_factory_run_status", return_value={}):
            for mode in ("summary", "full"):
                endpoint = ROOT + "bootstrap/" + self.scope + "&view=" + mode
                for _ in range(2):
                    page = self.client.get(endpoint)
                    self.assertEqual(page.status_code, 200, page.data)
                    self.assertIn(run.run_id, [item["runId"] for item in page.data["latestRuns"]])
                    self.no_payer(page.data)
                poll = self.client.get(ROOT + f"runs/{run.run_id}/" + self.scope + "&view=" + mode)
                self.assertEqual(poll.status_code, 200, poll.data)
                self.no_payer(poll.data)
        self.assertEqual(run.result, original)
        run.refresh_from_db()
        self.assertEqual(run.result["diagnostics"]["content_factory_response"]["detail"], raw)
