"""Synthetic reviewed runs, authenticated command targets and real ledger rows."""
from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from founder_articles import store
from founder_articles.tests.sample import article, without_pictures
from founder_tools.services import FounderCompanyContext
from roo.models import Ledger
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun

from . import first_article_entitlement as grants
from .article_briefs import BriefError
from .article_publication_evidence import expected_article_cancellation
from .dispatch_models import ContentFactoryDispatchOutbox
from .founder_journey_testing import make_new_journey_org
from .island_research import refund_empty_or_failed_research
from .models import WrittenArticle
from .research_delivery import DELIVERY_KEY, POLICY, reviewed_discovery_inputs
from .research_history import research_run
from .reviewed_lifecycle import CONTROL, ORDER, SETTLEMENT, active_orders, control, library, receipt, receipts, reconcile_reviewed_orders
from .reviewed_orders import _request_key, digest
from .tests_research_delivery_unit import PROFILE, SCOPE
from .website_failure_contract import canonical_bytes


@override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True, ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=0,
                   ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD=0, ARTICLES_FIRST_ARTICLE_CARD_ENABLED=True,
                   MY_STARTUP_REVIEWED_ORDERS_ENABLED=True, MY_STARTUP_ARTICLE_BRIEFS_ENABLED=True,
                   CONTENT_FACTORY_URL="https://writer.example.invalid", CONTENT_FACTORY_API_KEY="synthetic-writer",
                   CONTENT_FACTORY_READ_ONLY=False)
class ReviewedLifecycleTests(TransactionTestCase):
    def setUp(self):
        self.built = make_new_journey_org()
        self.user = self.built.owner
        self.org = self.built.organization
        self.context = FounderCompanyContext(self.built.company.profile, self.built.company, self.org)
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("No live requests")))

    def order(self, product="research", *, free=False, key="first", title="Growing herbs in shade"):
        token = _request_key(self.context, self.user, key)
        meta = {"user_id": self.user.pk, "company_id": str(self.built.company.pk), "client_request_id": key,
                "brief_id": str(uuid4()), "revision": 1, "product": product,
                "scope": SCOPE if product == "research" else None,
                "quote": {"price": 0 if free else 4, "payerLabel": "Free" if free else "Your points"}}
        if product == "research":
            workflow = "auto_discovery"
            request = {**reviewed_discovery_inputs(SCOPE, profile=PROFILE), "settlement_policy": POLICY}
        else:
            workflow = "article_generation"
            request = {"topic": title, "target_keyword": title, "saved_article": True, "delivery_mode": "content_only",
                       "delivery_mode_confirmed": True, "reviewed_instructions": {"notes": "Use pots only."}}
        if free:
            if product == "research":
                grant = grants.grant_topic_batch(organization=self.org, user=self.user, client_request_id=token,
                                                 requested_topic_count=4)
            else:
                grant = grants.reserve_entitlement(organization=self.org, user=self.user, client_request_id=token,
                    config=self.built.config, data={**request, "expected_cost_points": 0})
            self.assertIsNotNone(grant)
            request.update(grants.entitled_authorization(domain=self.org.domain, action="topic_discovery"
                                                         if product == "research" else "article_generation", ledger=grant))
        else:
            PointsService.credit_purchased_topup(user=self.user, delta=20, description="Synthetic points",
                                                idempotency_key=f"fixture:{key}")
            charge, _ = PointsService.spend(user=self.user, delta=4, source="CONTENT_FACTORY", description="Test",
                created_by_slack_id="fixture", idempotency_key=f"content_factory:topic_generation:charge:{token}",
                reference_type="CONTENT_FACTORY", reference_id=token)
            request.update(roo_points_ledger_id=str(charge.pk), roo_points_cost=4, roo_points_billing_status="charged")
        request.update(client_request_id=token, domain=self.org.domain, roo_points_requested_by_user_id=self.user.pk,
                       roo_points_billing_user_id=self.user.pk)
        meta["request_hash"] = digest(request)
        run = ContentFactoryRun.objects.create(organization=self.org, run_id=f"worker-{key}", workflow=workflow,
                domain=self.org.domain, run_request=request, status="running", current_step="plan_article")
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(hours=2))
        row = ContentFactoryDispatchOutbox.objects.create(
            organization=self.org, client_request_id=token, run_id=run.run_id, state="delivered",
            payload={"endpoint": "discovery" if product == "research" else "article", "workflow": workflow,
                     "request": request, "billing_user_id": str(self.user.pk), ORDER: meta})
        run.refresh_from_db()
        return row, run

    def check(self, row):
        return receipt(self.context, self.user, row)

    def deliver(self, run, options, *, state="completed"):
        run.status = state
        run.result = {**run.result, "selection_data": {"options": options}}
        run.save(update_fields=["status", "result"])
        refund_empty_or_failed_research(run)
        run.refresh_from_db()

    def test_replayed_empty_paid_search_posts_the_full_charge_once(self):
        row, run = self.order()
        self.deliver(run, [])
        self.deliver(run, [{"keyword": "a late suggestion", "suggested_title": "Late"}])
        status = self.check(row)
        self.assertEqual((status["qualifying"], status["refunded"], status["refundPending"]), (0, 4, 0))
        self.assertEqual(run.result[DELIVERY_KEY]["results"], [])
        credit = Ledger.objects.get(kind="REFUND")
        self.assertEqual((credit.user_id, credit.delta_microroo, str(credit.refund_of_id)),
                         (self.user.pk, 4_000_000, run.run_request["roo_points_ledger_id"]))

    def test_failed_ledger_preserves_classification_and_sweep_completes_when_orders_disabled(self):
        row, run = self.order()
        with patch.object(PointsService, "refund", side_effect=RuntimeError("synthetic interruption")):
            self.deliver(run, [{"keyword": "shade herbs", "suggested_title": "Shade herbs", "origin": "seed_fallback"}])
        self.assertEqual(run.result[DELIVERY_KEY]["delivery"]["state"], "suggestions_only")
        self.assertEqual((self.check(row)["refundPending"], self.check(row)["refunded"]), (4, 0))
        self.assertFalse(Ledger.objects.filter(kind="REFUND").exists())
        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False):
            reconcile_reviewed_orders(limit=20)
            self.assertEqual(self.check(row)["refunded"], 4)
        self.assertEqual(Ledger.objects.filter(kind="REFUND").count(), 1)

    def test_zero_and_partial_batch_keep_the_price_after_a_late_failure(self):
        row, run = self.order()
        option = {"keyword": "shade herbs", "suggested_title": "Shade herbs", "search_volume_evidence": {
            "country": "AU", "language": "en", "query": "shade herbs", "volume": 0, "source": "dataforseo_labs",
            "unit": "searches_per_month", "checked_at": timezone.now().isoformat(), "monthly_searches": []}}
        self.deliver(run, [option], state="awaiting_confirmation")
        self.deliver(run, [], state="failed")
        self.assertEqual(run.result[SETTLEMENT]["state"], "retained")
        status = self.check(row)
        self.assertEqual((status["state"], status["qualifying"], status["requested"]), ("partial", 1, 4))
        opened = research_run(self.context, run.run_id)
        self.assertEqual(opened["results"][0]["title"], "Shade herbs")
        self.assertEqual(library(self.context, self.user, "Shade herbs", 1)["items"][0]["id"], run.run_id)
        self.assertFalse(Ledger.objects.filter(kind="REFUND").exists())

    def test_a_free_search_stays_free_until_one_finds_something(self):
        for key, decision in (("first", "rerun_available"), ("second", "rerun_available"), ("third", "released")):
            row, run = self.order(free=True, key=key)
            self.deliver(run, [], state="failed" if key == "second" else "completed")
            self.deliver(run, [])
            self.assertEqual(self.check(row)["settlement"], decision)
        # Three tries in thirty days is the account's limit. After that a search costs points again.
        self.assertIsNone(grants.grant_topic_batch(organization=self.org, user=self.user, client_request_id="fourth",
                                                  requested_topic_count=4))
        self.assertEqual(sorted(key.partition(f"org:{self.org.pk}:")[2] for key in Ledger.objects.filter(
            reference_type=grants.REFERENCE_TYPE).values_list("idempotency_key", flat=True)),
            ["topics", "topics:3", "topics:3:released", "topics:released", "topics:retry", "topics:retry:released"])
        self.assertFalse(Ledger.objects.filter(kind__in=("SPEND", "REFUND")).exists())

    def test_a_free_search_that_finds_something_uses_the_free_one_up(self):
        row, run = self.order(free=True, key="first")
        self.deliver(run, [])
        row, run = self.order(free=True, key="second")
        self.deliver(run, [{"keyword": "shade herbs", "suggested_title": "Shade herbs", "search_volume_evidence": {
            "country": "AU", "language": "en", "query": "shade herbs", "volume": 90, "source": "dataforseo_labs",
            "unit": "searches_per_month", "checked_at": timezone.now().isoformat(), "monthly_searches": []}}])
        self.assertEqual(self.check(row)["settlement"], "consumed")
        self.assertIsNone(grants.grant_topic_batch(organization=self.org, user=self.user, client_request_id="third",
                                                  requested_topic_count=4))

    def test_unconfirmed_dispatch_unmatched_stamp_and_cancellation_never_refund(self):
        row, run = self.order()
        row.state = "awaiting_resolution"
        row.save(update_fields=["state"])
        self.deliver(run, [])
        row.state = "delivered"
        row.save(update_fields=["state"])
        self.deliver(run, [], state="cancelled")
        run.run_request["roo_points_ledger_id"] = "999999"
        run.save(update_fields=["run_request"])
        self.deliver(run, [])
        self.assertNotIn(DELIVERY_KEY, run.result)
        self.assertFalse(Ledger.objects.filter(kind="REFUND").exists())

    def test_blocked_research_uses_existing_return_without_inventing_a_delivery(self):
        row, run = self.order()
        self.deliver(run, [], state="blocked")
        self.assertNotIn(DELIVERY_KEY, run.result)
        self.assertEqual(self.check(row)["refunded"], 4)

    def test_article_revision_is_current_after_a_late_duplicate_and_library_keeps_older_keyword(self):
        row, run = self.order("article", free=True)
        saved = store.keep(run, without_pictures())
        changed = store.edit(saved.pk, [{"do": "words", "part": "title", "html": "Edited title"}],
                             number=0, press="author-after-first-delivery", user=self.user)
        replay = store.keep(run, article())
        self.assertEqual(replay.number, changed.article.number)
        status = self.check(row)
        self.assertEqual((status["title"], status["articleRevision"], status["state"], len(status["issues"])),
                         ("Edited title", 1, "partial", 2))
        WrittenArticle.objects.create(organization=self.org, title="Original title", slug="old", category="garden",
                                      source_run_id=run.run_id, primary_keyword="historical phrase")
        for phrase in ("historical phrase", "original title", "edited title", "tree that lasts", "growing herbs"):
            page = library(self.context, self.user, phrase, 1)
            self.assertEqual((page["total"], page["partial"]), (1, False))
            self.assertEqual(page["items"][0]["id"], str(saved.pk))
        with patch("content_factory.reviewed_library.shown_articles", side_effect=ValueError("unavailable")):
            page = library(self.context, self.user, "", 1)
            self.assertTrue(page["partial"])
            self.assertEqual(page["total"], 1)
        other = make_new_journey_org()
        other_context = FounderCompanyContext(other.company.profile, other.company, other.organization)
        self.assertEqual(active_orders(other_context, other.owner), [])
        with self.assertRaises(BriefError):
            receipt(other_context, other.owner, row)

    def stop_receipt(self, run):
        body = {**expected_article_cancellation(run), "purpose": "article_cancellation", "cancelled": True,
                "outcome": "no_article_effect", "delivered_value": False, "generation": 0, "state_version": 1,
                "watermark": {"operation_id": None, "attempt": None, "cancelled": True}}
        return {"article_cancellation_v1": {**body, "receipt_id": sha256(canonical_bytes(body)).hexdigest()}}

    def test_switch_waits_for_proof_and_replays_the_exact_child(self):
        row, run = self.order("article", free=True)
        self.assertTrue(self.check(row)["canSwitch"])
        self.assertEqual(self.check(row)["phase"], "Planning the article")
        def restart(context, user, original, title, key):
            self.assertEqual((original.pk, title, key), (row.pk, "Another idea", "swap"))
            return self.order("article", free=True, title=title, key=key)[0]
        with (patch("content_factory.reviewed_orders.preflight_replacement"),
              patch("content_factory.reviewed_orders.restart_free_article", side_effect=restart) as begin,
              patch("content_factory.vibe_marketing_views._call_content_factory_run_action",
                    return_value={"status": "cancelled"}) as stop):
            def swap(title):
                return control(self.context, self.user, row, "switch", title, "swap")
            with self.assertRaises(BriefError):
                swap("  growing HERBS in shade! ")
            stop.assert_not_called()
            self.assertEqual(swap("Another idea")["state"], "stopping")
            self.assertEqual(self.check(row)["settlement"], "reserved")
            begin.assert_not_called()
            run.result = self.stop_receipt(run)
            run.save(update_fields=["result"])
            child = swap("Another idea")
            self.assertEqual(child["title"], "Another idea")
            self.assertEqual(swap("Another idea"), child)
            with self.assertRaises(BriefError):
                swap("Different choice")
            self.assertEqual((stop.call_count, begin.call_count), (1, 1))
            self.assertEqual(self.check(row)["state"], "stopped")
            self.assertFalse(child["canSwitch"])

    def test_original_draft_wins_while_the_worker_is_stopping(self):
        row, run = self.order("article", free=True)
        def finish(**kwargs):
            store.keep(run, article())
            return self.stop_receipt(run)
        with (patch("content_factory.reviewed_orders.preflight_replacement"),
              patch("content_factory.reviewed_orders.restart_free_article") as begin,
              patch("content_factory.vibe_marketing_views._call_content_factory_run_action", side_effect=finish)):
            status = control(self.context, self.user, row, "switch", "Another idea", "swap")
        self.assertIsNotNone(status["articleId"])
        begin.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.payload[CONTROL]["state"], "delivered")

    def test_ordinary_stop_after_writing_consumes_the_attempt(self):
        row, run = self.order("article", free=True)
        self.assertIn("uses your free article", self.check(row)["stopConsequence"])
        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action",
                   return_value=self.stop_receipt(run)) as stop:
            for _ in range(2):
                result = control(self.context, self.user, row, "stop", None, "stop")
                self.assertEqual((result["state"], result["settlement"]), ("stopped", "consumed"))
        stop.assert_called_once()

    def real_order(self, *, scope=None, free=True):
        from types import SimpleNamespace
        from . import reviewed_orders as orders
        from .article_briefs import article_brief_service
        from .tests_article_briefs_unit import ONCE
        self.enterContext(override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=free,
                          MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=True,
                          ARTICLES_REQUIRE_CONNECTED_WEBSITE=False,
                          ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=False))
        if not free:
            PointsService.credit_purchased_topup(user=self.user, delta=20, description="Test", idempotency_key="fund")
        self.enterContext(patch("content_factory.vibe_marketing_views._lookup_content_factory_dispatch_by_key",
                                return_value=("not_received", {})))
        def worker(url, *, json, **kwargs):
            self.assertNotIn(ORDER, json)
            token = json["client_request_id"]
            return SimpleNamespace(status_code=202, json=lambda: {"run_id": f"worker-{token}", "status": "queued"})
        self.posts = self.enterContext(patch("integrations.http_client.post", side_effect=worker))
        self.briefs = article_brief_service(self.context, self.user)
        data = {**orders.defaults(self.context, self.user), "reader": ONCE, "reviewTitle": "Grow balcony herbs",
                "writerNotes": "Use pots only. No drilling.", "privateNotes": "Private scratch notes"}
        self.brief = self.briefs.create("first-brief", data)[0]["id"]
        args = (self.context, self.user, self.brief, 1, "research" if scope else "article", scope)
        quote = orders.quote(*args)
        row = orders.place(*args, quote["quoteId"], "original")
        self.assertEqual(row.state, "delivered", row.last_error)
        run = ContentFactoryRun.objects.get(run_id=row.run_id)
        ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(hours=2), status="running")
        run.refresh_from_db()
        return row, run

    def test_real_outbox_and_snapshot_replays_cannot_forge_or_replace_a_return(self):
        from .service_views import _sync_content_factory_run_snapshot
        row, run = self.real_order(scope={**SCOPE, "kind": "custom", "seed": "shade herbs"}, free=False)
        for attempt in range(2):
            data = {"domain": self.org.domain, "workflow": "auto_discovery", "status": "completed",
                    "run_request": {"client_request_id": row.client_request_id},
                    "result": {"selection_data": {"options": []},
                               DELIVERY_KEY: {"delivery": {"classificationFrozen": True, "qualifying": 4}},
                               SETTLEMENT: {"state": "retained"}}}
            _sync_content_factory_run_snapshot(run_id=run.run_id, data=data, step_states={})
            status = self.check(row)
            self.assertEqual((status["settlement"], status["refunded"], status["qualifying"]), ("refunded", 4, 0))
        self.assertEqual((Ledger.objects.filter(kind="REFUND").count(), self.posts.call_count), (1, 1))

    def test_pausing_replacements_or_drafts_cannot_sacrifice_the_original(self):
        row, run = self.real_order()
        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action") as stop:
            for allowed in ("article,research", "switch,research", ""):
                with override_settings(MY_STARTUP_REVIEWED_OPERATIONS=allowed):
                    status = self.check(row)
                    self.assertFalse(status["canSwitch"])
                    self.assertTrue(status["canStop"])
                    with self.assertRaises(BriefError):
                        control(self.context, self.user, row, "switch", "Winter pruning", "swap")
            stop.assert_not_called()
        self.assertTrue(self.check(row)["canSwitch"])
        self.assertEqual(self.posts.call_count, 1)

    def test_real_free_replacement_uses_original_review_and_replays_once(self):
        row, run = self.real_order()
        self.assertTrue(self.check(row)["canSwitch"])
        self.briefs.discard(self.brief, 1)
        def replace():
            return control(self.context, self.user, row, "switch", "Winter pruning for fruit trees", "switch-key")
        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action",
                   return_value=self.stop_receipt(run)) as stop:
            with override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=True), self.assertRaises(BriefError):
                replace()
            stop.assert_not_called()
            child = replace()
            self.assertEqual(child["clientRequestId"], "switch-key", child)
            self.assertEqual(child, replace())
            stop.assert_called_once()
        self.assertEqual(child["price"], 0)
        self.assertEqual(self.posts.call_count, 2)
        final = self.posts.call_args.kwargs["json"]
        self.assertEqual(final["topic"], "Winter pruning for fruit trees")
        self.assertEqual(final["reviewed_instructions"]["notes"], "Use pots only. No drilling.")
        self.assertNotIn("Private scratch notes", str(final))
        self.assertEqual(len(grants._rows(self.org.pk).attempts), 2)
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
        self.assertFalse(child["canSwitch"])

    def test_definitely_rejected_replacement_shows_both_outcomes_and_charges_nothing(self):
        row, run = self.real_order()
        with (patch("content_factory.vibe_marketing_views._call_content_factory_run_action",
                    return_value=self.stop_receipt(run)) as stop,
              patch("content_factory.vibe_marketing_views._lookup_content_factory_dispatch_by_key",
                    return_value=("rejected", {}))):
            for _ in range(2):
                child = control(self.context, self.user, row, "switch", "Winter pruning for fruit trees", "switch-key")
                self.assertEqual((child["state"], child["settlement"]), ("failed", "exhausted"))
                self.assertIn("The original stopped", child["issues"][0])
            stop.assert_called_once()
        self.assertEqual(self.check(row)["state"], "stopped")
        self.assertEqual((len(grants._rows(self.org.pk).attempts), self.posts.call_count), (2, 1))
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())

    def test_recovery_sweep_retries_the_same_switch_after_losing_contact(self):
        row, run = self.real_order()
        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action",
                   side_effect=TimeoutError("Synthetic lost acknowledgement")):
            self.assertEqual(control(self.context, self.user, row, "switch", "Winter pruning", "swap")["state"],
                             "stopping")
        run.result = self.stop_receipt(run)
        run.save(update_fields=["result"])
        ContentFactoryDispatchOutbox.objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(minutes=10))
        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action") as stop:
            reconcile_reviewed_orders(limit=5)
            reconcile_reviewed_orders(limit=5)
            stop.assert_not_called()
            child = control(self.context, self.user, row, "switch", "Winter pruning", "swap")
        self.assertEqual((child["title"], child["clientRequestId"]), ("Winter pruning", "swap"))
        self.assertEqual((self.posts.call_count, ContentFactoryDispatchOutbox.objects.count()), (2, 2))

    def test_replacement_refused_after_confirmed_stop_preserves_unused_attempt(self):
        row, run = self.real_order()
        with (patch("content_factory.vibe_marketing_views._call_content_factory_run_action",
                    return_value=self.stop_receipt(run)) as stop,
              patch("content_factory.reviewed_orders.restart_free_article",
                    side_effect=BriefError(409, "changed", "Review the article again.")) as begin):
            for _ in range(2):
                original = control(self.context, self.user, row, "switch", "Winter pruning", "swap")
                self.assertEqual((original["state"], original["settlement"]), ("stopped", "released"))
                self.assertIn("The replacement could not start", original["issues"][0])
            stop.assert_called_once()
            begin.assert_called_once()
        self.assertTrue(grants.entitlement_state(self.org, self.user)["free"])
        self.assertEqual((self.posts.call_count, len(grants._rows(self.org.pk).attempts)), (1, 1))

    def test_deleted_draft_is_never_an_editor_destination(self):
        from .run_cancellation import DRAFT_DELETED_AT_KEY
        row, run = self.order("article", free=True)
        store.keep(run, article())
        run.status = "completed"
        run.result = {DRAFT_DELETED_AT_KEY: timezone.now().isoformat()}
        run.save(update_fields=["status", "result"])
        status = self.check(row)
        self.assertEqual((status["state"], status["articleId"], status["articleRevision"]), ("unavailable", None, None))
        self.assertEqual(library(self.context, self.user, "", 1)["total"], 0)

    def test_paid_stop_waits_for_a_posted_return_and_preserves_one_refund(self):
        from .reconciliation import _settle_sweep_refunds
        row, run = self.real_order(free=False)
        price = row.payload[ORDER]["quote"]["price"]
        self.assertGreater(price, 0)
        self.assertEqual(self.check(row)["settlement"], "charged")
        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action",
                   return_value=self.stop_receipt(run)) as stop:
            stopped = control(self.context, self.user, row, "stop", None, "stop-key")
            self.assertEqual((stopped["state"], stopped["refunded"], stopped["refundPending"]), ("stopped", 0, price))
            for _ in range(2):
                _settle_sweep_refunds(limit=20)
                confirmed = control(self.context, self.user, row, "stop", None, "stop-key")
                self.assertEqual((confirmed["refunded"], confirmed["refundPending"]), (price, 0))
            stop.assert_called_once()
        self.assertEqual(Ledger.objects.filter(kind="REFUND").count(), 1)

    def test_workspace_receipts_have_single_read_parity_and_constant_history_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        first, run = self.order(key="paid")
        self.deliver(run, [])
        saved, writing = self.order("article", free=True, key="free")
        store.keep(writing, without_pictures())
        with CaptureQueriesContext(connection) as initial:
            before = receipts(self.context, self.user)
        self.assertEqual(before, [self.check(saved), self.check(first)])
        self.assertEqual(before[1]["refunded"], 4)
        for number in range(3):
            row, run = self.order(key=f"later{number}")
            self.deliver(run, [])
        with CaptureQueriesContext(connection) as repeated:
            after = receipts(self.context, self.user)
        self.assertEqual(len(after), 5)
        self.assertEqual(len(initial), len(repeated))
        self.assertEqual(after, [self.check(row) for row in active_orders(self.context, self.user)])
        other = make_new_journey_org()
        other_context = FounderCompanyContext(other.company.profile, other.company, other.organization)
        self.assertEqual(receipts(other_context, other.owner), [])
        with self.assertRaises(BriefError):
            receipts(self.context, other.owner)
