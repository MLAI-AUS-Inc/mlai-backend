"""Article quotes and debits without a database or network."""
from datetime import datetime, timezone
from contextlib import nullcontext
from types import SimpleNamespace as Obj
from unittest.mock import patch

from django.test import SimpleTestCase

from content_factory.activation import article_capabilities
from content_factory import vibe_marketing_views as views
from content_factory.billing import (
    build_roo_points_authorization_payload,
    build_roo_points_payload,
    get_content_factory_article_cost_points,
    get_content_factory_content_island_topic_cost_points,
)
from integrations.services import article_generation as service
from startup_updates.benefits import has_monthly_update_discount


def _legacy_atomic(using=None, *args, **kwargs):
    """Keep both Django atomic decorator/context forms pure in ORM fixtures."""
    return using if callable(using) else nullcontext()


class _NoOwnedRunRows:
    """An empty canonical Run selector for these explicitly legacy fixtures."""
    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args):
        return self

    def select_for_update(self, *args, **kwargs):
        return self

    def first(self):
        return None

    def exists(self):
        return False

    def __iter__(self):
        return iter(())

    def __getitem__(self, key):
        if isinstance(key, slice):
            return []
        raise IndexError(key)


class _LegacyRunLookupTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        # Real ownership/lineage predicates still execute. These old Job-based
        # fixtures have no canonical owned Run rows; model reads stay pure.
        self.enterContext(patch("workflow_runs.models.ContentFactoryRun.objects", _NoOwnedRunRows()))


class ArticleAdmissionQuoteTests(_LegacyRunLookupTests):
    def setUp(self):
        super().setUp()
        self.user = Obj(pk=7, email="requester@example.test")
        self.payer = Obj(pk=8)
        self.context = Obj(organization=Obj(pk=9, id=9, domain="example.test"))
        self.enterContext(patch.object(views, "get_content_factory_article_cost_points", return_value=12))
        self.enterContext(patch("content_factory.company_billing.resolve_content_billing_user", return_value=self.payer))
        self.ledgers = self.enterContext(patch("roo.models.Ledger.objects.filter"))
        self.ledgers.return_value.first.return_value = None
        self.ledgers.return_value.exists.return_value = False
        self.lineage_jobs = self.enterContext(patch("content_factory.models.ContentFactoryJob.objects.filter"))
        self.lineage_jobs.return_value.exists.return_value = False
        outboxes = self.enterContext(patch("content_factory.dispatch_models.ContentFactoryDispatchOutbox.objects.filter"))
        outboxes.return_value.first.return_value = None
        self.editorial = self.enterContext(patch.object(views, "_refresh_article_editorial_payload", return_value=None))
        self.admission = self.enterContext(patch.object(views, "_validate_article_start_admission"))
        self.enterContext(patch.object(views.transaction, "atomic", side_effect=_legacy_atomic))
        self.enterContext(patch.object(views, "founder_actor_id_for_user", return_value="founder:7"))
        self.enterContext(patch.object(views, "_roo_points_balance_for_user", return_value=20))
        self.charge = self.enterContext(patch.object(views, "charge_content_factory_request_for_user",
            return_value=(self.payer, Obj(id=10), 12)))
        self.outbox = self.enterContext(patch("content_factory.dispatch_outbox.reserve_dispatch"))

    def charge_request(self, data, **payload):
        return views._charge_roo_points_for_article(Obj(user=self.user, data=data),
            context=self.context, payload=payload)

    def assert_rejected_before_new_work(self, result, *, cost_points=12):
        self.assertEqual(result[:3], (None, None, None))
        self.assertEqual(result[3].status_code, 409)
        self.assertEqual(result[3].data["code"], "roo_points_quote_changed")
        self.assertEqual(result[3].data["costPoints"], cost_points)
        for seam in (self.editorial, self.admission, self.charge, self.outbox):
            seam.assert_not_called()

    def test_new_article_requires_request_body_quote_even_when_payload_has_price(self):
        for data in ({}, {"expectedCostPoints": None}, {"expected_cost_points": None}):
            with self.subTest(data=data):
                self.assert_rejected_before_new_work(self.charge_request(data, expected_cost_points=12))
        self.ledgers.assert_not_called()

    def test_invalid_quotes_cannot_admit_new_articles(self):
        for name in ("expectedCostPoints", "expected_cost_points"):
            for value in (True, False, "12", 12.0, -12, 0, 6, [], {}):
                with self.subTest(name=name, value=value):
                    self.assert_rejected_before_new_work(self.charge_request({name: value}))

    def test_fabricated_or_uncharged_request_id_cannot_replace_consent(self):
        for data, payload in (({"clientRequestId": "uncharged"}, {}),
                ({}, {"client_request_id": "fabricated", "expected_cost_points": 12})):
            with self.subTest(data=data, payload=payload):
                self.assert_rejected_before_new_work(self.charge_request(data, **payload))
        self.assertEqual(self.ledgers.call_args.kwargs,
            {"idempotency_key": "content_factory:charge:fabricated", "kind": "SPEND"})

    def test_foreign_payer_or_non_article_debit_cannot_replace_consent(self):
        for payer_id, source in ((self.user.pk, "CONTENT_FACTORY"), (self.payer.pk, "OTHER")):
            self.ledgers.return_value.first.return_value = Obj(pk=10, user_id=payer_id, kind="SPEND",
                source=source, delta_microroo=-6_000_000, idempotency_key="content_factory:charge:article-7",
                reference_type="CONTENT_FACTORY", reference_id="article-7")
            with self.subTest(payer_id=payer_id, source=source):
                self.assert_rejected_before_new_work(self.charge_request({}, client_request_id="article-7"))

    def test_omitted_quote_retry_accepts_verified_same_payer_original_price(self):
        original = Obj(pk=10, id=10, user_id=self.payer.pk, kind="SPEND", source="CONTENT_FACTORY", delta_microroo=-6_000_000,
            idempotency_key="content_factory:charge:article-7", reference_type="CONTENT_FACTORY", reference_id="article-7")
        self.ledgers.return_value.first.return_value = original
        self.lineage_jobs.return_value.exists.return_value = True
        self.charge.return_value = (self.payer, original, 6)
        result = self.charge_request({}, client_request_id="article-7")
        self.assertEqual(result[:2], (self.payer, original))
        self.assertIsNone(result[3])
        self.assertIsNone(self.charge.call_args.kwargs["article_request"]["expected_cost_points"])
        self.assertEqual(self.outbox.call_args.kwargs["payload"]["roo_points_cost"], 6)

    def test_paid_retry_cannot_bypass_an_invalid_supplied_quote(self):
        self.ledgers.return_value.first.return_value = Obj(pk=10, user_id=self.payer.pk, kind="SPEND",
            source="CONTENT_FACTORY", delta_microroo=-6_000_000, idempotency_key="content_factory:charge:article-7",
            reference_type="CONTENT_FACTORY", reference_id="article-7")
        self.lineage_jobs.return_value.exists.return_value = True
        self.assert_rejected_before_new_work(self.charge_request({"expectedCostPoints": "6"}, client_request_id="article-7"), cost_points=6)

    def test_refunded_retry_returns_billing_denial_before_outbox_or_spend(self):
        original = Obj(pk=10, user_id=self.payer.pk, kind="SPEND", source="CONTENT_FACTORY", delta_microroo=-12_000_000,
            idempotency_key="content_factory:charge:article-7", reference_type="CONTENT_FACTORY", reference_id="article-7")
        self.ledgers.return_value.first.return_value = original
        self.ledgers.return_value.exists.return_value = True
        self.lineage_jobs.return_value.exists.return_value = True
        self.charge.side_effect = lambda **kwargs: service._charge_content_factory_user(user=kwargs["user"],
            created_by_slack_id=kwargs["actor_id"], article_request=kwargs["article_request"],
            resolved_domain=kwargs["resolved_domain"], prevalidated_admission=kwargs["prevalidated_admission"])
        with patch("organizations.models.Organization.objects.filter") as organizations, \
                patch("roo.services.PointsService.spend") as spend:
            organizations.return_value.only.return_value.first.return_value = Obj(pk=9)
            result = self.charge_request({"expectedCostPoints": 12}, client_request_id="article-7")
        self.assertEqual(result[:3], (None, None, None))
        self.assertEqual(result[3].status_code, 409)
        self.assertEqual(result[3].data["code"], "content_factory_billing_key_conflict")
        self.assertEqual(result[3].data["detail"], "The original article payment is unavailable for this company and request.")
        spend.assert_not_called()
        self.outbox.assert_not_called()

    def test_current_confirmed_quote_is_accepted_in_either_spelling(self):
        for name in ("expectedCostPoints", "expected_cost_points"):
            with self.subTest(name=name):
                self.assertIsNone(self.charge_request({name: 12})[3])
        self.ledgers.assert_not_called()

    def test_cheaper_current_price_is_accepted_within_confirmed_ceiling(self):
        for name in ("expectedCostPoints", "expected_cost_points"):
            with self.subTest(name=name):
                self.assertIsNone(self.charge_request({name: 18})[3])
        self.charge.assert_called()

    def test_research_keeps_omitted_quote_compatibility(self):
        self.assertIsNone(views._quoted_price_response(Obj(data={}), cost_points=3))


class ArticleOriginalAdmissionProofTests(_LegacyRunLookupTests):
    def test_original_debit_requires_same_company_and_no_refund_before_shared_spend(self):
        user = Obj(pk=7)
        ledger = Obj(pk=10, user_id=7, kind="SPEND", source="CONTENT_FACTORY", delta_microroo=-6_000_000,
            idempotency_key="content_factory:charge:original", reference_type="CONTENT_FACTORY", reference_id="original")
        row = Obj(organization_id=9, payload={"billing_user_id": "7", "request": {
            "domain": "example.test", "roo_points_ledger_id": "10"}})
        for shape in ("same-company", "other-company", "unbound", "refunded"):
            with self.subTest(shape=shape), patch.object(service, "require_article_activation"), \
                 patch("content_factory.company_billing.resolve_content_billing_user", return_value=user), \
                 patch("roo.models.Ledger.objects.filter") as ledgers, \
                 patch("organizations.models.Organization.objects.filter") as organizations, \
                 patch("content_factory.models.ContentFactoryJob.objects.filter") as jobs, \
                 patch("content_factory.dispatch_models.ContentFactoryDispatchOutbox.objects.filter") as outboxes, \
                 patch("roo.services.PointsService.spend", return_value=(ledger, False)) as spend:
                ledgers.return_value.first.return_value = ledger
                ledgers.return_value.exists.return_value = shape == "refunded"
                organizations.return_value.only.return_value.first.return_value = Obj(pk=20 if shape == "other-company" else 9)
                jobs.return_value.exists.return_value = False
                outboxes.return_value.first.return_value = None if shape == "unbound" else row
                kwargs = dict(user=user, created_by_slack_id="mlai_user:7", article_request={"client_request_id": "original"},
                    resolved_domain="other.test" if shape == "other-company" else "example.test")
                if shape == "same-company":
                    self.assertEqual(service._charge_content_factory_user(**kwargs)[2], 6)
                    spend.assert_called_once()
                else:
                    with self.assertRaises(service.ArticleGenerationError) as error:
                        service._charge_content_factory_user(**kwargs)
                    self.assertEqual(error.exception.code, "content_factory_billing_key_conflict")
                    spend.assert_not_called()


    def test_concurrent_reused_debit_is_revalidated_for_company_and_refund(self):
        user = Obj(pk=7)
        ledger = Obj(pk=10, user_id=7, kind="SPEND", source="CONTENT_FACTORY", delta_microroo=-12_000_000,
            idempotency_key="content_factory:charge:original", reference_type="CONTENT_FACTORY", reference_id="original")
        for shape in ("same-company", "other-company", "refunded"):
            with self.subTest(shape=shape), patch.object(service, "require_article_activation"), \
                 patch.object(service, "get_content_factory_article_cost_points", return_value=12), \
                 patch("content_factory.company_billing.resolve_content_billing_user", return_value=user), \
                 patch("roo.models.Ledger.objects.filter") as ledgers, \
                 patch("organizations.models.Organization.objects.filter") as organizations, \
                 patch("content_factory.models.ContentFactoryJob.objects.filter") as jobs, \
                 patch("content_factory.dispatch_models.ContentFactoryDispatchOutbox.objects.filter") as outboxes, \
                 patch("roo.services.PointsService.spend", return_value=(ledger, False)) as spend:
                ledgers.return_value.first.side_effect = [None, ledger]
                ledgers.return_value.exists.return_value = shape == "refunded"
                organizations.return_value.only.return_value.first.return_value = Obj(pk=9)
                jobs.return_value.exists.return_value = False
                outboxes.return_value.first.return_value = Obj(organization_id=20 if shape == "other-company" else 9,
                    payload={"billing_user_id": "7", "request": {"domain": "example.test", "roo_points_ledger_id": "10"}})
                kwargs = dict(user=user, created_by_slack_id="mlai_user:7", article_request={
                    "client_request_id": "original", "expected_cost_points": 12}, resolved_domain="example.test")
                if shape == "same-company":
                    self.assertEqual(service._charge_content_factory_user(**kwargs)[2], 12)
                else:
                    with self.assertRaises(service.ArticleGenerationError) as error:
                        service._charge_content_factory_user(**kwargs)
                    self.assertEqual(error.exception.code, "content_factory_billing_key_conflict")
                spend.assert_called_once()


class ArticlePricingTests(_LegacyRunLookupTests):
    def setUp(self):
        super().setUp()
        self.user = Obj(pk=7, email="pricing@example.test")

    def test_every_domain_has_twelve_point_base_price(self):
        for domain in ("example.com", "mlai.au", "https://www.mlai.au", ""):
            with self.subTest(domain=domain):
                self.assertEqual(get_content_factory_article_cost_points(domain), 12)

    def test_current_monthly_benefit_halves_every_domain_price(self):
        with patch("startup_updates.benefits.has_monthly_update_discount", return_value=True) as benefit:
            for domain in ("example.com", "mlai.au"):
                self.assertEqual(get_content_factory_article_cost_points(domain, user=self.user), 6)
            benefit.assert_called_with(self.user)

    def test_missing_or_expired_benefit_keeps_twelve_point_price(self):
        with patch("startup_updates.benefits.has_monthly_update_discount", return_value=False):
            self.assertEqual(get_content_factory_article_cost_points("mlai.au", user=self.user), 12)

    def test_shared_benefit_uses_existing_eligibility_and_melbourne_day(self):
        now = datetime(2026, 10, 18, 14, 0, tzinfo=timezone.utc)
        with patch("django.utils.timezone.now", return_value=now), \
             patch("roo.services.CoworkingService._has_ready_monthly_update", return_value=True) as eligible:
            self.assertTrue(has_monthly_update_discount(self.user))
        self.assertEqual(eligible.call_args.args, (self.user, datetime(2026, 10, 19).date()))

    def test_capabilities_quote_the_requesting_founders_price(self):
        with patch("startup_updates.benefits.has_monthly_update_discount", return_value=True):
            discounted = article_capabilities(domain="example.com", user=self.user)
        regular = article_capabilities(domain="example.com")
        self.assertEqual(discounted["prices"]["article"], 6)
        self.assertEqual(regular["prices"]["article"], 12)
        self.assertEqual(discounted["prices"]["research"], regular["prices"]["research"])

    def test_a_new_picture_costs_what_the_server_says_and_nothing_for_ourselves(self):
        from content_factory.article_review_billing import image_regeneration_cost
        for price, cost in ((3, 3), (0, 0), (None, None), (-1, None), ("3", None)):
            with self.subTest(price=price), self.settings(CONTENT_FACTORY_IMAGE_REGENERATION_COST_POINTS=price):
                self.assertEqual(image_regeneration_cost("paid.example"), cost)
                self.assertEqual(image_regeneration_cost("mlai.au"), 0)

    def test_article_payload_has_no_free_domain_exception(self):
        payload = build_roo_points_payload(domain="mlai.au", action="article_generation", current_balance=5)
        self.assertEqual((payload["cost_points"], payload["required_points"], payload["free_domain"]), (12, 12, False))
        for cost in (6, 12):
            auth = build_roo_points_authorization_payload(domain="mlai.au", action="article_generation",
                cost_points=cost, billing_status="charged", ledger_id=9)
            self.assertEqual(auth["roo_points_required"], cost)
            self.assertFalse(auth["free_domain"])
        self.assertEqual(get_content_factory_content_island_topic_cost_points("mlai.au"), 0)

    def charge(self, *, price, expected, existing=None):
        with patch.object(service, "require_article_activation"), \
             patch("content_factory.company_billing.resolve_content_billing_user", return_value=self.user), \
             patch("roo.models.Ledger.objects.filter") as ledgers, \
             patch("organizations.models.Organization.objects.filter") as organizations, \
             patch("content_factory.dispatch_models.ContentFactoryDispatchOutbox.objects.filter") as outboxes, \
             patch.object(service, "get_content_factory_article_cost_points", return_value=price), \
             patch("content_factory.models.ContentFactoryJob.objects") as jobs, \
             patch("roo.services.PointsService.spend", return_value=(Obj(pk=9), existing is None)) as spend:
            self.last_spend = spend
            ledgers.return_value.first.return_value = (Obj(pk=9, user_id=7, kind="SPEND", source="CONTENT_FACTORY",
                idempotency_key="content_factory:charge:article-7", reference_type="CONTENT_FACTORY", reference_id="article-7",
                delta_microroo=existing.delta * 1_000_000) if existing else None)
            ledgers.return_value.exists.return_value = False
            organizations.return_value.only.return_value.first.return_value = Obj(pk=9)
            outboxes.return_value.first.return_value = None
            # The company's own paid request; nothing was given back.
            jobs.filter.side_effect = lambda *args, **fields: Obj(
                exists=lambda: bool(existing) and fields.get("billing_status") != "refunded")
            result = service._charge_content_factory_user(user=self.user, created_by_slack_id="mlai_user:7",
                article_request={"client_request_id": "article-7", "expectedCostPoints": expected}, resolved_domain="mlai.au")
        return result, spend

    def test_original_charge_from_a_different_payer_has_a_typed_conflict(self):
        with patch.object(service, "require_article_activation"), \
             patch("content_factory.company_billing.resolve_content_billing_user", return_value=Obj(pk=8)), \
             patch("roo.models.Ledger.objects.filter") as ledger, \
             patch("roo.services.PointsService.spend") as spend:
            ledger.return_value.first.return_value = Obj(user_id=self.user.pk, source="CONTENT_FACTORY")
            with self.assertRaises(service.ArticleGenerationError) as error:
                service._charge_content_factory_user(user=self.user, created_by_slack_id="mlai_user:7",
                    article_request={"client_request_id": "article-7"}, resolved_domain="mlai.au")
        self.assertEqual(error.exception.code, "content_factory_billing_key_conflict")
        spend.assert_not_called()

    def test_regular_and_discounted_quotes_are_the_actual_debit(self):
        for price in (6, 12):
            result, spend = self.charge(price=price, expected=price)
            self.assertEqual(result[2], price)
            self.assertEqual(spend.call_args.kwargs["delta"], price)

    def test_changed_quote_rejects_before_spending(self):
        with self.assertRaises(service.ArticleGenerationError) as error:
            self.charge(price=12, expected=6)
        self.assertEqual(error.exception.payload["costPoints"], 12)
        self.last_spend.assert_not_called()

    def test_new_shared_article_charge_requires_a_valid_confirmed_quote(self):
        for expected in (None, True, "12", 12.0, 0):
            with self.subTest(expected=expected), self.assertRaises(service.ArticleGenerationError) as error:
                self.charge(price=12, expected=expected)
            self.assertEqual(error.exception.payload["code"], "roo_points_quote_changed")
            self.assertEqual(error.exception.payload["costPoints"], 12)
            self.last_spend.assert_not_called()

    def test_shared_original_paid_retry_may_omit_its_quote(self):
        result, spend = self.charge(price=12, expected=None, existing=Obj(delta=-6))
        self.assertEqual(result[2], 6)
        self.assertEqual(spend.call_args.kwargs["delta"], 6)

    def test_retry_retains_original_discount_after_expiry(self):
        result, spend = self.charge(price=12, expected=6, existing=Obj(delta=-6))
        self.assertEqual(result[2], 6)
        self.assertEqual(spend.call_args.kwargs["delta"], 6)
