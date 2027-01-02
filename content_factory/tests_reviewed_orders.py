"""Reviewed order transactions, with real synthetic accounts and only a stub worker."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from founder_tools.services import FounderCompanyContext
from roo.models import Ledger, PointsAccount
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun

from . import reviewed_orders as orders
from .article_briefs import article_brief_service, BriefError
from .dispatch_models import ContentFactoryDispatchOutbox as Outbox
from .dispatch_outbox import process_dispatch_outbox
from .founder_journey_testing import make_new_journey_org
from .tests_article_briefs_unit import ONCE


MARKET = {"country": "AU", "language": "en"}
CUSTOM = {"kind": "custom", "requestedTopicCount": 4, "market": MARKET, "seed": "shade herbs"}
GENERAL = {"kind": "general", "requestedTopicCount": 4, "market": MARKET}
SETTINGS = dict(MY_STARTUP_REVIEWED_ORDERS_ENABLED=True, MY_STARTUP_ARTICLE_BRIEFS_ENABLED=True,
                MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=True, ARTICLES_FREE_FIRST_ARTICLE_ENABLED=False,
                ARTICLES_REQUIRE_CONNECTED_WEBSITE=False, ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=False,
                CONTENT_FACTORY_URL="https://writer.invalid", CONTENT_FACTORY_API_KEY="test-only",
                CONTENT_FACTORY_READ_ONLY=False)


@override_settings(**SETTINGS)
class ReviewedOrdersTests(TestCase):
    def setUp(self):
        self.built = make_new_journey_org()
        self.user, self.org = self.built.owner, self.built.organization
        self.org.seed_keywords = ["balcony gardening"]
        self.org.competitors = ["not-for-custom.test"]
        self.org.save(update_fields=["seed_keywords", "competitors"])
        self.ctx = FounderCompanyContext(profile=self.built.company.profile, company=self.built.company,
                                         organization=self.org)
        self.briefs = article_brief_service(self.ctx, self.user)
        self.changes = {**orders.defaults(self.ctx, self.user), "reader": ONCE, "reviewTitle": "Grow herbs",
                        "writerNotes": "Pots only. No drilling.", "privateNotes": "Unsent personal details"}
        self.brief = self.briefs.create("brief", self.changes)[0]["id"]
        self.lookup = self.enterContext(patch(
            "content_factory.vibe_marketing_views._lookup_content_factory_dispatch_by_key",
            return_value=("not_received", {})))
        self.worker = self.enterContext(patch("integrations.http_client.post",
            return_value=SimpleNamespace(status_code=202, content=True, json=lambda: {"run_id": "worker-1", "status": "queued"})))

    def fund(self, count):
        PointsService.credit_purchased_topup(user=self.user, delta=count, description="Synthetic",
                                            idempotency_key=f"test-fund-{count}")

    def preview(self, scope=CUSTOM):
        return orders.quote(self.ctx, self.user, self.brief, 1, "research" if scope else "article", scope)

    def place(self, quote, key="first"):
        return orders.place(self.ctx, self.user, self.brief, 1, quote["product"], quote["scope"], quote["quoteId"], key)

    def deliver(self, row):
        process_dispatch_outbox(only_id=row.pk)
        row.refresh_from_db()
        self.assertEqual((row.state, row.run_id), ("delivered", "worker-1"), row.last_error)
        run = ContentFactoryRun.objects.get(run_id=row.run_id)
        self.assertNotIn("dispatch_pending_resolution", run.run_request)
        return run

    def test_review_is_read_only_and_spend_respects_minimum(self):
        before = PointsAccount.objects.count()
        self.assertFalse(self.preview()["allowed"])
        self.assertEqual(PointsAccount.objects.count(), before)
        self.fund(9)
        for scope in (GENERAL, CUSTOM):
            quote = self.preview(scope)
            self.assertEqual((quote["price"], quote["minimumBalance"], quote["available"]), (4, 10, 9))
            self.assertIn("1 more point", quote["reason"])
            with self.assertRaises(BriefError):
                self.place(quote)
        self.assertFalse(Outbox.objects.exists())
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
        self.fund(1)
        row = self.place(self.preview())
        self.assertEqual(orders._balance(self.user), 6)
        request = row.payload["request"]
        self.assertEqual(request["reviewed_research"]["seed_keywords"], [CUSTOM["seed"]])
        self.assertEqual(request["reviewed_research"]["competitors"], [])
        self.assertEqual(request["custom_topic_context"], self.changes["writerNotes"])
        self.assertNotIn(self.changes["privateNotes"], str(row.payload))
        self.assertEqual(row.payload[orders.ORDER]["scope"], CUSTOM)
        self.assertEqual(request["settlement_policy"], "manual_topic_v1")
        self.assertFalse(self.worker.called)
        self.deliver(row)
        self.assertTrue(self.worker.call_args.args[0].endswith("/api/runs/discovery"))
        self.assertNotIn(orders.ORDER, self.worker.call_args.kwargs["json"])

    def test_writer_delivers_exact_reviewed_snapshot_and_replays_after_discard(self):
        self.fund(12)
        quote = self.preview(None)
        row = self.place(quote)
        self.briefs.discard(self.brief, 1)
        run = self.deliver(row)
        fields = self.worker.call_args.kwargs["json"]
        self.assertTrue(fields["saved_article"])
        self.assertEqual(fields["delivery_mode"], "content_only")
        self.assertEqual(fields["reviewed_instructions"]["notes"], self.changes["writerNotes"])
        self.assertEqual(fields["reviewed_instructions"]["article_only_reader"]["description"], ONCE["description"])
        self.assertNotIn(self.changes["privateNotes"], str(run.run_request))
        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False), patch.object(orders, "_now", return_value=9999999999):
            self.assertEqual(self.place(quote).pk, row.pk)
            self.assertEqual(orders.lookup(self.ctx, self.user, "first").pk, row.pk)
            with self.assertRaises(BriefError):
                self.place({**quote, "quoteId": quote["quoteId"] + "x"})
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)
        self.assertEqual(self.worker.call_count, 1)

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_grant_race_does_not_fall_through_to_paid_or_redispatch(self):
        self.fund(25)
        for count in (1, 4, 5, 8):
            quote = self.preview({**CUSTOM, "requestedTopicCount": count})
            self.assertEqual(quote["price"], 0 if count <= 4 else count)
        for count in (0, 9, 4.0, True):
            with self.assertRaises(BriefError):
                self.preview({**CUSTOM, "requestedTopicCount": count})
        quote = self.preview()
        others = self.preview(GENERAL)
        row = self.place(quote)
        self.assertEqual(row.payload["request"]["roo_points_billing_status"], "entitled")
        self.assertEqual(self.place(quote).pk, row.pk)
        for later in (quote, others):
            with self.assertRaises(BriefError):
                self.place(later, "another-device")
        self.assertEqual(Outbox.objects.count(), 1)
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    def test_atomic_rollback_after_payment_and_before_receipt(self):
        self.fund(12)
        for free in (True, False):
            with override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=free):
                quote = self.preview()
                with patch("content_factory.dispatch_outbox.reserve_dispatch", side_effect=RuntimeError):
                    with self.assertRaises(RuntimeError):
                        self.place(quote)
                self.assertEqual(orders._balance(self.user), 12)
                self.assertFalse(Ledger.objects.filter(source="CONTENT_FACTORY").exists())
                self.assertFalse(Outbox.objects.exists())
                self.assertFalse(ContentFactoryRun.objects.exists())
                self.assertFalse(self.worker.called)

    def test_uncertain_transport_recovers_by_key_even_after_disabling_writes(self):
        self.fund(12)
        quote = self.preview()
        row = self.place(quote)
        self.worker.side_effect = TimeoutError()
        process_dispatch_outbox(only_id=row.pk)
        self.assertEqual(self.place(quote).state, "pending")
        self.assertFalse(Ledger.objects.filter(kind="REFUND").exists())
        self.lookup.return_value = ("started", {"run_id": "recovered", "client_request_id": row.client_request_id})
        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False):
            process_dispatch_outbox(only_id=row.pk, now=timezone.now() + timedelta(hours=1))
        row.refresh_from_db()
        self.assertEqual(row.run_id, "recovered")
        self.assertEqual(row.state, "delivered")
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(ContentFactoryRun.objects.count(), 1)

    def test_payer_at_equal_price_and_expiry_require_new_review(self):
        self.fund(20)
        quote = self.preview(None)
        with patch.object(orders, "_now", return_value=9999999999), self.assertRaises(BriefError):
            self.place(quote)
        self.org.billing_user = self.user
        self.org.save(update_fields=["billing_user"])
        with self.assertRaises(BriefError):
            self.place(quote)
        self.assertEqual(self.preview(None)["payer"], "company")
        self.assertFalse(Outbox.objects.exists())

    def test_changed_voice_or_profile_invalidates_consent(self):
        self.fund(20)
        quote = self.preview(None)
        self.org.seed_keywords = ["another topic"]
        self.org.save(update_fields=["seed_keywords"])
        with self.assertRaises(BriefError):
            self.place(quote)
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_disabled_reader_before_dispatch_releases_only_confirmed_unstarted_grant(self):
        row = self.place(self.preview(None))
        self.assertEqual(row.payload["request"]["roo_points_billing_status"], "entitled")
        with override_settings(MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=False):
            process_dispatch_outbox(only_id=row.pk)
        row.refresh_from_db()
        self.assertEqual(row.state, "failed", row.last_error)
        self.assertFalse(self.worker.called)
        self.assertTrue(Ledger.objects.filter(idempotency_key__endswith=":attempt:1:released").exists())
        self.assertEqual(ContentFactoryRun.objects.get().status, "failed")

    def shared(self):
        from founder_tools.models import StartupMembership, VibeRaisingCompany
        other = make_new_journey_org().owner
        company = self.built.company
        company.membership_policy = VibeRaisingCompany.SHARED_ACCESS
        company.save(update_fields=["membership_policy"])
        for user in (other, self.user):
            StartupMembership.objects.create(company=company, user=user, source="test", joined_at=timezone.now())
        self.org.billing_user = other
        self.org.save(update_fields=["billing_user"])
        PointsService.credit_purchased_topup(user=other, delta=33, description="Synthetic", idempotency_key="payer")
        return other

    def test_shared_company_wallet_is_confidential_and_research_stays_personal(self):
        from founder_tools.models import VibeRaisingProfile
        payer = self.shared()
        quote = self.preview(None)
        self.assertEqual((quote["payer"], quote["available"], quote["allowed"]), ("company", None, True))
        self.assertNotIn(payer.email, str(quote))
        self.assertFalse(self.preview()["allowed"])
        row = self.place(quote)
        self.assertEqual(Ledger.objects.get(kind="SPEND").user_id, payer.pk)
        self.assertEqual(row.payload["request"]["roo_points_requested_by_user_id"], self.user.pk)
        self.assertNotIn("roo_points_balance", row.payload["request"])
        other = FounderCompanyContext(VibeRaisingProfile.objects.get(user=payer), self.built.company, self.org)
        self.assertIsNone(orders.lookup(other, payer, "first"))
        with self.assertRaises(BriefError):
            orders.place(other, payer, self.brief, 1, "article", None, quote["quoteId"], "first")
        self.deliver(row)

    def test_removed_payer_no_fallback_and_no_permission_to_send(self):
        from founder_tools.models import StartupMembership
        payer = self.shared()
        self.fund(20)
        row = self.place(self.preview(None))
        StartupMembership.objects.filter(company=self.built.company, user=payer).update(removed_at=timezone.now())
        process_dispatch_outbox(only_id=row.pk)
        self.worker.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.state, "failed")
        self.assertEqual(orders._balance(payer), 33)
        self.assertEqual(orders._balance(self.user), 20)
        self.assertEqual(Ledger.objects.get(kind="REFUND").user_id, payer.pk)

    def test_company_price_rises_or_payer_leaves_before_submit_never_spends_personal_points(self):
        from founder_tools.models import StartupMembership

        payer = self.shared()
        self.fund(30)
        with patch("startup_updates.benefits.has_monthly_update_discount", return_value=True):
            discounted = self.preview(None)
        self.assertEqual((discounted["price"], discounted["available"]), (6, None))
        with self.assertRaises(BriefError) as changed:
            self.place(discounted)
        self.assertEqual(changed.exception.status, 409)
        full = self.preview(None)
        self.assertEqual((full["payer"], full["price"], full["available"]), ("company", 12, None))
        StartupMembership.objects.filter(company=self.built.company, user=payer).update(removed_at=timezone.now())
        with self.assertRaises(BriefError) as removed:
            self.place(full)
        self.assertEqual(removed.exception.payload["code"], "company_billing_founder_unavailable")
        self.assertEqual((orders._balance(payer), orders._balance(self.user)), (33, 30))
        self.assertFalse(Outbox.objects.exists())
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
        self.assertEqual(self.briefs.read(self.brief)["revision"], 1)
        self.worker.assert_not_called()

    def test_first_article_benefit_uses_requester_and_invalidates_when_price_falls(self):
        payer = self.shared()
        quote = self.preview(None)
        with patch("startup_updates.benefits.has_monthly_update_discount", side_effect=lambda u: u.pk == self.user.pk):
            with self.assertRaises(BriefError):
                self.place(quote)
            discounted = self.preview(None)
            self.assertEqual(discounted["price"], 6)
            row = self.place(discounted)
            self.assertEqual(row.payload["request"]["roo_points_cost"], 6)
            self.assertEqual(orders._balance(payer), 27)

    def test_approved_catalogue_byline_voice_and_notes_are_frozen_and_never_upgraded(self):
        from .tests_article_voice_unit import profile
        from .tests_editorial_catalog_unit import approved_catalog
        config = self.built.config
        config.authors = [{"id": "byline", "name": "Ada Example", "role": "Founder"}]
        config.pillar_strategy = {**approved_catalog(), "article_voice": {**profile(), "version": 1}}
        config.save(update_fields=["authors", "pillar_strategy"])
        self.fund(12)
        self.brief = self.briefs.create("approved", {**self.changes, **orders.defaults(self.ctx, self.user)})[0]["id"]
        quote = self.preview(None)
        config.pillar_strategy["article_voice"]["version"] = 2
        config.save(update_fields=["pillar_strategy"])
        with self.assertRaises(BriefError):
            self.place(quote)
        config.pillar_strategy["article_voice"]["version"] = 1
        config.save(update_fields=["pillar_strategy"])
        row = self.place(quote)
        config.pillar_strategy["article_voice"]["version"] = 3
        config.save(update_fields=["pillar_strategy"])
        self.deliver(row)
        sent = self.worker.call_args.kwargs["json"]
        self.assertEqual(sent["article_voice"]["version"], 1)
        self.assertEqual(sent["author_id"], "byline")
        self.assertEqual(sent["editorial_brief"]["audience_id"], "BUILDER")

    def test_saved_theme_is_scoped_and_skips_residual_minimum(self):
        from .models import ContentIsland
        ContentIsland.objects.create(organization=self.org, name="Herbs", slug="herbs", status="visible",
                                     pillar_keyword="herb garden")
        self.fund(4)
        scope = {**GENERAL, "kind": "saved_theme", "themeSlug": "herbs"}
        quote = self.preview(scope)
        self.assertEqual(quote["minimumBalance"], 4)
        row = self.place(quote)
        self.deliver(row)
        sent = self.worker.call_args.kwargs["json"]
        self.assertEqual(sent["content_island_slug"], "herbs")
        self.assertEqual(sent["reviewed_research"]["seed_keywords"], ["herb garden"])
        self.assertEqual(sent["reviewed_research"]["competitors"], [])

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_an_empty_free_search_leaves_the_next_one_free(self):
        from .reviewed_lifecycle import settle_reviewed_research
        first = self.preview()
        for number in (1, 2, 3):        # Three in thirty days is the account's limit.
            row = self.place(self.preview(), f"search-{number}")
            self.assertEqual(row.payload["request"]["roo_points_billing_status"], "entitled")
            self.worker.return_value.json = lambda: {"run_id": f"worker-{number}", "status": "queued"}
            process_dispatch_outbox(only_id=row.pk)
            run = ContentFactoryRun.objects.get(run_id=f"worker-{number}")
            run.result = {"selection_data": {"options": []}}
            run.status = "awaiting_confirmation"
            run.save(update_fields=["status", "result"])
            settle_reviewed_research(run)
            with self.assertRaises(BriefError):
                self.place(first, "stale-device")
        self.assertEqual(self.preview()["price"], 4)
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True, ARTICLES_FIRST_ARTICLE_CARD_ENABLED=True)
    def test_switch_keeps_original_reviewed_notes_and_one_exact_confirmed_replacement(self):
        from hashlib import sha256
        from .article_publication_evidence import expected_article_cancellation
        from .reviewed_lifecycle import control, receipt
        from .website_failure_contract import canonical_bytes
        row = self.place(self.preview(None))
        run = self.deliver(row)
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="running", current_step="plan_article",
                                                           created_at=timezone.now() - timedelta(hours=2))
        run.refresh_from_db()
        self.assertTrue(receipt(self.ctx, self.user, row)["canSwitch"])
        proof = {**expected_article_cancellation(run), "purpose": "article_cancellation", "cancelled": True,
                 "outcome": "no_article_effect", "delivered_value": False, "generation": 0, "state_version": 1,
                 "watermark": {"operation_id": None, "attempt": None, "cancelled": True}}
        reply = {"article_cancellation_v1": {**proof, "receipt_id": sha256(canonical_bytes(proof)).hexdigest()}}
        self.briefs.save(self.brief, 1, {"writerNotes": "These later edits have not been ordered."})
        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action", return_value=reply) as stop:
            def switch():
                return control(self.ctx, self.user, row, "switch", "Watering in summer", "switch")
            child = switch()
            self.assertEqual(child["title"], "Watering in summer", child)
            self.assertEqual(child, switch())
            stop.assert_called_once()
        second = orders.lookup(self.ctx, self.user, "switch")
        self.assertEqual(second.payload["request"]["reviewed_instructions"]["notes"], self.changes["writerNotes"])
        self.assertEqual(Outbox.objects.count(), 2)
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    def test_legacy_topic_http_replay_and_conflict_do_not_repeat_worker_or_consume_reviewed_quote(self):
        from .vibe_marketing_views import start_article_research
        self.fund(20)
        body = {"clientRequestId": "first", "requestedTopicCount": 4, "expectedCostPoints": 4}
        def post(**changes):
            return start_article_research(user=self.user, context=self.ctx, data={**body, **changes})
        response = post()
        self.assertEqual(response.status_code, 202, response.data)
        prior = Outbox.objects.get()
        self.assertNotIn(orders.ORDER, prior.payload)
        self.assertNotIn("settlement_policy", prior.payload["request"])
        self.assertIsNone(orders.lookup(self.ctx, self.user, "first"))
        self.assertEqual(post().data["runId"], response.data["runId"])
        self.assertEqual(post(customTopicTitle="Different title").status_code, 409)
        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False):
            self.assertEqual(post().data["runId"], response.data["runId"])
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)
        self.assertNotEqual(self.place(self.preview()).pk, prior.pk)

    def test_legacy_theme_http_crash_after_charge_recovers_correct_endpoint(self):
        from .island_research import research_request_key, validate_research_brief
        from .vibe_marketing_views import _charge_roo_points_for_content_island_topic_generation as charge
        self.fund(1)
        def admit(subject):
            data = {"subject": subject, "clientRequestId": "explore-herbs", "expectedCostPoints": 1}
            brief = validate_research_brief(data)
            key = research_request_key(self.org.pk, self.user.pk, data["clientRequestId"], brief)
            payload = {"domain": self.org.domain, "island_research_brief": brief, "client_request_id": key,
                       "requested_topic_count": 1, "request_source": "roo_slackbot"}
            return charge(SimpleNamespace(user=self.user, data=data), context=self.ctx, payload=payload,
                          scope_request_id=False)[2]
        self.assertIsNone(admit("Growing herbs"))
        self.assertEqual(admit("Different content").status_code, 409)
        self.assertEqual(admit("Growing herbs").status_code, 202)
        row = Outbox.objects.get()
        process_dispatch_outbox(only_id=row.pk, now=timezone.now() + timedelta(minutes=3))
        self.assertTrue(self.worker.call_args.args[0].endswith("/api/runs/island-research"))
        self.assertEqual(ContentFactoryRun.objects.get().workflow, "island_refresh")
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)

    def test_delayed_authenticated_callback_wins_lost_legacy_response_without_another_post(self):
        from .dispatch_binding import bind_dispatch_token_run, require_our_article
        from .website_contract import WebsiteAuthorityError
        self.fund(12)
        row = self.place(self.preview())
        self.worker.side_effect = TimeoutError()
        process_dispatch_outbox(only_id=row.pk)
        original = ContentFactoryRun.objects.get()
        signal = {"client_request_id": row.client_request_id, "workflow": "auto_discovery", "domain": self.org.domain}
        for mismatch in ({"domain": "unrelated.test"}, {"workflow": "article_generation"},
                         {"run_request": {"requested_topic_count": 1}}):
            self.assertIsNone(bind_dispatch_token_run(client_request_id=row.client_request_id, remote_run_id="false",
                                                     authenticated_payload={**signal, **mismatch}))
            with self.assertRaises(WebsiteAuthorityError):
                require_our_article(original, {**signal, **mismatch})
        bound = bind_dispatch_token_run(client_request_id=row.client_request_id, remote_run_id="slow",
                                        authenticated_payload=signal)
        self.assertEqual(original.pk, bound.pk)
        bound.status, bound.result = "running", {"progress": "callback arrived"}
        bound.save(update_fields=["status", "result"])
        # The key read replica still reports absent. The authenticated callback
        # already supplied the identity and retained all the billing lineage.
        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False):
            process_dispatch_outbox(only_id=row.pk, now=timezone.now() + timedelta(minutes=5))
        row.refresh_from_db()
        bound.refresh_from_db()
        self.assertEqual((row.state, row.run_id), ("delivered", "slow"))
        self.assertEqual((bound.status, bound.result["progress"]), ("running", "callback arrived"))
        self.assertNotIn("dispatch_pending_resolution", bound.run_request)
        self.assertEqual(self.worker.call_count, 1)
        self.assertFalse(Ledger.objects.filter(kind="REFUND").exists())

    def test_reviewed_snapshot_can_arrive_before_post_acknowledgement(self):
        from .dispatch_binding import bind_portable_dispatch_snapshot
        self.fund(12)
        row = self.place(self.preview())
        payload = {"domain": self.org.domain, "workflow": "auto_discovery", "run_request": row.payload["request"]}
        run = bind_portable_dispatch_snapshot(remote_run_id="early", payload=payload)
        self.assertEqual(run.run_id, "early")
        self.lookup.return_value = ("unknown", {})
        process_dispatch_outbox(only_id=row.pk)
        row.refresh_from_db()
        self.assertEqual((row.state, row.run_id), ("delivered", "early"))
        self.worker.assert_not_called()

    def test_final_post_timeout_does_not_refund_or_resurrect_a_released_token(self):
        from .dispatch_binding import bind_dispatch_token_run, require_our_article
        from .dispatch_outbox import MAX_ATTEMPTS
        from .website_contract import WebsiteAuthorityError
        self.fund(12)
        quote = self.preview()
        row = self.place(quote)
        Outbox.objects.filter(pk=row.pk).update(attempts=MAX_ATTEMPTS - 1)
        self.worker.side_effect = TimeoutError()
        process_dispatch_outbox(only_id=row.pk)
        row.refresh_from_db()
        self.assertEqual(row.state, "awaiting_resolution")
        self.assertFalse(Ledger.objects.filter(kind="REFUND").exists())
        process_dispatch_outbox(only_id=row.pk, now=timezone.now() + timedelta(hours=1))
        row.refresh_from_db()
        self.assertEqual(row.state, "failed")
        self.assertEqual(Ledger.objects.filter(kind="REFUND").count(), 1)
        self.assertEqual(orders._balance(self.user), 12)
        self.assertIsNone(bind_dispatch_token_run(client_request_id=row.client_request_id, remote_run_id="too_late"))
        with self.assertRaises(WebsiteAuthorityError):
            require_our_article(None, {"workflow": "auto_discovery", "client_request_id": row.client_request_id})
        self.assertEqual(self.place(quote).pk, row.pk)
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(ContentFactoryRun.objects.get().status, "failed")

    def test_cross_founder_http_replays_retain_distinct_author_and_nonce(self):
        from founder_tools.models import VibeRaisingProfile
        from .vibe_marketing_views import start_article_research
        payer = self.shared()
        self.fund(14)
        other = FounderCompanyContext(VibeRaisingProfile.objects.get(user=payer), self.built.company, self.org)
        data = {"clientRequestId": "first", "requestedTopicCount": 4, "expectedCostPoints": 4}
        response = start_article_research(user=self.user, context=self.ctx, data=data)
        self.assertEqual(response.data["runId"], "worker-1")
        self.worker.return_value.json = lambda: {"run_id": "worker-2", "status": "queued"}
        response = start_article_research(user=payer, context=other, data=data)
        self.assertEqual(response.data["runId"], "worker-2")
        self.assertEqual(start_article_research(user=self.user, context=self.ctx, data=data).data["runId"], "worker-1")
        self.assertEqual(self.worker.call_count, 2)
        reviewed = self.place(self.preview())
        self.assertIsNone(orders.lookup(other, payer, "first"))
        self.assertEqual(orders.lookup(self.ctx, self.user, "first").pk, reviewed.pk)
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 3)
        self.assertEqual(Outbox.objects.count(), 3)

    def test_pausing_one_operation_preserves_other_starts_and_acknowledged_receipts(self):
        self.fund(35)
        research = self.preview()
        article = self.preview(None)
        with override_settings(MY_STARTUP_REVIEWED_OPERATIONS="article"):
            self.assertTrue(self.preview(None)["allowed"])
            with self.assertRaises(BriefError) as paused:
                self.place(research)
            self.assertEqual(paused.exception.status, 503)
        with override_settings(MY_STARTUP_REVIEWED_OPERATIONS="research"):
            with self.assertRaises(BriefError):
                self.place(article)
            row = self.place(research)
        with override_settings(MY_STARTUP_REVIEWED_OPERATIONS=""):
            self.assertEqual(self.place(research).pk, row.pk)
            self.deliver(row)
            self.assertEqual(orders.lookup(self.ctx, self.user, "first").pk, row.pk)
        self.assertEqual(Outbox.objects.count(), 1)
        self.assertEqual(self.worker.call_count, 1)

    def test_write_pause_rejects_unordered_quote_and_preserves_reserved_receipt(self):
        self.fund(20)
        quote = self.preview()
        article = self.preview(None)
        row = self.place(quote)
        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False):
            with self.assertRaises(BriefError):
                self.place(article, "separate")
            self.assertEqual(self.place(quote).pk, row.pk)
            self.deliver(row)
        self.assertEqual(Outbox.objects.count(), 1)
        self.assertEqual(self.worker.call_count, 1)

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True, ARTICLES_FREE_SETUP_RESEARCH_ENABLED=True)
    def test_first_profile_starter_is_independent_and_cannot_claim_second_free_topic_batch(self):
        from .startup_first_profile import is_first_topics, start_topic_batch
        quote = self.preview()
        self.assertTrue(quote["free"])
        run_id = start_topic_batch(self.built.company)
        self.assertEqual(run_id, "worker-1")
        self.assertTrue(is_first_topics(ContentFactoryRun.objects.get()))
        self.assertEqual(start_topic_batch(self.built.company), run_id)
        with self.assertRaises(BriefError):
            self.place(quote)
        self.worker.assert_called_once()
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    def test_legacy_http_acknowledgement_cannot_claim_another_startups_run(self):
        from .vibe_marketing_views import start_article_research
        self.fund(12)
        unrelated = make_new_journey_org().organization
        victim = ContentFactoryRun.objects.create(run_id="wrong-tenant", workflow="auto_discovery",
            domain=unrelated.domain, organization=unrelated, status="running", run_request={"client_request_id": "other"})
        self.worker.return_value.json = lambda: {"run_id": victim.run_id, "status": "failed"}
        body = {"clientRequestId": "legacy", "requestedTopicCount": 4, "expectedCostPoints": 4}
        response = start_article_research(user=self.user, context=self.ctx, data=body)
        row = Outbox.objects.get()
        self.assertEqual(response.data["runId"], row.client_request_id)
        self.lookup.return_value = ("started", {"run_id": "foreign", "client_request_id": "unrelated"})
        process_dispatch_outbox(only_id=row.pk, now=timezone.now() + timedelta(minutes=4))
        row.refresh_from_db()
        self.assertEqual(row.state, "awaiting_resolution")
        self.assertFalse(ContentFactoryRun.objects.filter(run_id="foreign").exists())
        self.lookup.return_value = ("started", {"run_id": "correct", "client_request_id": row.client_request_id})
        process_dispatch_outbox(only_id=row.pk, now=timezone.now() + timedelta(hours=1))
        row.refresh_from_db()
        victim.refresh_from_db()
        self.assertEqual((row.state, row.run_id, victim.status), ("delivered", "correct", "running"))
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)
        self.assertFalse(Ledger.objects.filter(kind="REFUND").exists())
