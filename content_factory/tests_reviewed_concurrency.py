"""Independent PostgreSQL sessions exercising the reviewed founder commands."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.db import OperationalError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from founder_tools.services import FounderCompanyContext
from roo.models import Ledger
from workflow_runs.models import ContentFactoryRun

from . import reviewed_lifecycle as lifecycle
from . import reviewed_orders as orders
from . import tests_reviewed_lifecycle as lifecycle_fixtures
from . import tests_reviewed_orders as fixtures
from .article_briefs import BriefError, article_brief_service
from .article_briefs_store import locked_briefs
from .contract import REVIEWED_REQUEST_SOURCE
from .dispatch_models import ContentFactoryDispatchOutbox as Outbox


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locks")
@override_settings(**fixtures.SETTINGS, ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=0,
                   ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD=0, ARTICLES_FIRST_ARTICLE_CARD_ENABLED=True)
class ReviewedConcurrencyTests(TransactionTestCase):
    setUp = fixtures.ReviewedOrdersTests.setUp
    fund = fixtures.ReviewedOrdersTests.fund
    preview = fixtures.ReviewedOrdersTests.preview
    place = fixtures.ReviewedOrdersTests.place

    def race(self, fn):
        """Cross a real connection barrier before using independently loaded actors and rows."""
        ready = Barrier(2, timeout=15)

        def client(i):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid, = cursor.fetchone()
                user = type(self.user).objects.get(pk=self.user.pk)
                company = type(self.built.company).objects.get(pk=self.built.company.pk)
                org = type(self.org).objects.get(pk=self.org.pk)
                context = FounderCompanyContext(company.profile, company, org)
                ready.wait()
                try:
                    return pid, fn(context, user, i)
                except BriefError as error:
                    return pid, error
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.map(client, range(2))
        self.assertNotEqual(left[0], right[0])
        return [left[1], right[1]]

    def race_order(self, quote, keys):
        def order(context, user, i):
            return orders.place(context, user, self.brief, 1, quote["product"], quote["scope"],
                                quote["quoteId"], keys[i])
        return self.race(order)

    def test_two_devices_saving_the_same_revision_preserve_one_acknowledged_edit(self):
        def update(context, user, i):
            return article_brief_service(context, user).save(self.brief, 1, {"reviewTitle": f"Device {i}"})
        results = self.race(update)
        saved, = [item for item in results if isinstance(item, dict)]
        conflict, = [item for item in results if isinstance(item, BriefError)]
        self.assertEqual(conflict.status, 409)
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(self.briefs.read(self.brief), saved)

    def test_a_founder_can_look_while_other_work_holds_the_startup(self):
        """A page never waits for a background job or another device. Saving still does."""
        self.fund(40)
        self.race_order(self.preview(None), ["one", "one"])
        looks = {
            "briefs": lambda context, user: article_brief_service(context, user).list(),
            "brief": lambda context, user: article_brief_service(context, user).read(self.brief),
            "defaults": orders.defaults,
            "orders": lifecycle.receipts,
            "pending": lifecycle.active_orders,
            "order": lambda context, user: lifecycle.receipt(context, user, orders.lookup(context, user, "one")),
            "library": lambda context, user: lifecycle.library(context, user, "", 1),
        }

        def save(context, user):
            return article_brief_service(context, user).save(self.brief, 1, {"reviewTitle": "Herbs for a balcony"})

        def elsewhere(task):
            """Another connection, which gives up where it would have to wait."""
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '300ms'")
                user = type(self.user).objects.get(pk=self.user.pk)
                company = type(self.built.company).objects.get(pk=self.built.company.pk)
                return task(FounderCompanyContext(company.profile, company, company.organization), user)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), locked_briefs(self.ctx, self.user, write=True):
                for name, look in looks.items():
                    with self.subTest(name):
                        self.assertTrue(pool.submit(elsewhere, look).result(timeout=20))
                with self.assertRaises(OperationalError):
                    pool.submit(elsewhere, save).result(timeout=20)
            self.assertEqual(pool.submit(elsewhere, save).result(timeout=20)["revision"], 2)

    def test_distinct_keys_on_one_paid_review_cannot_spend_twice(self):
        self.fund(40)
        quote = self.preview(None)
        results = self.race_order(quote, ["phone", "desktop"])
        self.assertEqual(sum(isinstance(result, Outbox) for result in results), 1, results)
        self.assertEqual(sum(isinstance(result, BriefError) and result.status == 409 for result in results), 1)
        self.assertEqual(Outbox.objects.get().state, "delivered")
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(orders._balance(self.user), 40 - quote["price"])

    def test_repeated_paid_confirm_and_two_refund_callbacks_while_starts_are_off(self):
        self.fund(25)
        left, right = self.race_order(self.preview(), ["same", "same"])
        self.assertEqual(left.pk, right.pk)
        row = Outbox.objects.get()
        self.assertEqual(row.state, "delivered", row.last_error)
        self.assertEqual(self.worker.call_count, 1)
        self.assertEqual(self.worker.call_args.kwargs["json"]["request_source"], REVIEWED_REQUEST_SOURCE)
        self.assertEqual(Ledger.objects.filter(kind="SPEND").count(), 1)
        run = ContentFactoryRun.objects.get(run_id=row.run_id)
        run.result = {"selection_data": {"options": []}}
        run.status = "completed"
        run.save(update_fields=["result", "status"])

        def refund(context, user, i):
            lifecycle.settle_reviewed_research(ContentFactoryRun.objects.get(pk=run.pk))
            return lifecycle.receipt(context, user, row)["refunded"]

        with override_settings(MY_STARTUP_REVIEWED_ORDERS_ENABLED=False):
            self.assertEqual(self.race(refund), [4, 4])
            self.assertEqual(orders.lookup(self.ctx, self.user, "same").pk, row.pk)
        self.assertEqual(Ledger.objects.filter(kind="REFUND").count(), 1)
        self.assertEqual(orders._balance(self.user), 25)

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_distinct_keys_cannot_reprice_the_same_included_search(self):
        self.fund(25)
        quote = self.preview()
        self.assertEqual(quote["price"], 0)
        results = self.race_order(quote, ["phone", "desktop"])
        self.assertEqual(sum(isinstance(result, BriefError) and result.status == 409 for result in results), 1)
        self.assertEqual(Outbox.objects.get().payload["request"]["roo_points_billing_status"], "entitled")
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
        self.assertEqual(self.worker.call_count, 1)

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_simultaneous_switch_cannot_stop_or_replace_twice(self):
        def post(url, *, json, **kwargs):
            return SimpleNamespace(status_code=202, json=lambda: {"run_id": "worker-" + json["client_request_id"],
                                                                  "status": "queued"})

        self.worker.side_effect = post
        row, duplicate = self.race_order(self.preview(None), ["original", "original"])
        self.assertEqual(row.pk, duplicate.pk)
        row.refresh_from_db()
        run = ContentFactoryRun.objects.get(run_id=row.run_id)
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="running", created_at=timezone.now() - timedelta(hours=2))
        run.refresh_from_db()
        proof = lifecycle_fixtures.ReviewedLifecycleTests.stop_receipt(self, run)

        def switch(context, user, i):
            return lifecycle.control(context, user, row, "switch", "Prune the apple tree", "replacement")

        with patch("content_factory.vibe_marketing_views._call_content_factory_run_action", return_value=proof) as stop:
            results = self.race(switch)
            self.assertTrue(all(isinstance(item, dict) for item in results), results)
            replay = switch(self.ctx, self.user, 0)
            stop.assert_called_once()
        self.assertEqual((replay["clientRequestId"], replay["price"]), ("replacement", 0))
        self.assertEqual(Outbox.objects.count(), 2)
        self.assertEqual(self.worker.call_count, 2)
        for call in self.worker.call_args_list:
            self.assertEqual(call.kwargs["json"]["request_source"], REVIEWED_REQUEST_SOURCE)
        self.assertFalse(Ledger.objects.filter(kind="SPEND").exists())
