"""A founder's Stop counts from the press on, also when the writer can't be reached: nothing undoes it, what was paid comes
back, and the writer hears of it as soon as it can."""
from datetime import timedelta
import io
import json
from urllib.parse import urlsplit
from uuid import uuid4

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
import requests
import urllib3

from content_factory import vibe_marketing_views as views
from content_factory.dispatch_outbox import process_dispatch_outbox
from content_factory.first_article_entitlement import entitlement_state
from content_factory.founder_journey import project_founder_journey
from content_factory.models import ResearchedKeyword
from content_factory.reconciliation import _settle_sweep_refunds, run_content_factory_reconciliation_sweep
from content_factory.tests_first_article_entitlement import EntitlementFixture
from founder_articles import runs
from founder_articles.tests.test_team import _Pressed
from founder_articles.tests.test_unwritten import LIVE
from integrations import http_client
from roo.models import Ledger
from roo.services import PointsService
from workflow_runs.models import ContentFactoryRun


@override_settings(**{**LIVE, "ARTICLES_FREE_FIRST_ARTICLE_ENABLED": False})
class StoppedTests(_Pressed):
    def setUp(self):
        super().setUp()
        self.points(self.user)
        self.had = self.balance()
        self.is_, self.orders, self.stops, self.meanwhile, self.receipt = "here", {}, [], None, {}
        self.replace(requests.sessions.Session, "request", side_effect=self.reached)
        self.replace(http_client, "post", side_effect=lambda url, **sent: self.reached("POST", url, **sent))

    def reached(self, method, url, *, json=None, params=None, **_):
        """The writer: "here", "away", or "deaf" when it does what it is asked and its answer gets lost."""
        if self.is_ == "away":
            raise requests.ConnectionError("The writer is away.")
        answer = self.does(method.upper(), urlsplit(url).path, json, params)
        if self.is_ == "deaf":
            raise requests.ReadTimeout("The answer got lost.")
        return answer

    def does(self, method, path, body, params):
        if path == "/api/runs/lookup":
            if params["client_request_id"] not in self.orders:
                return self.says(404, detail="No such client_request_id.")
            run_id = self.orders[params["client_request_id"]]
            return self.says(200, key_status="dispatched", run_id=run_id) if run_id else self.says(
                200, key_status="failed", error="backend_rejected:not_allowed")
        if path == "/api/runs/article":
            if self.meanwhile:
                self.meanwhile()
            return self.says(202, run_id=self.orders.setdefault(body["client_request_id"], f"run-{uuid4().hex}"), status="queued")
        if path == "/health":
            return self.says(200, runtime={"version": "2.1.0"})
        run_id = path.split("/")[3]
        if run_id not in self.orders.values():
            return self.says(404, detail=f"Run '{run_id}' not found")
        if method == "POST":
            self.assertEqual(path, f"/api/runs/{run_id}/cancel")
            self.stops.append((run_id, body["cancellation_reason"], body["cancelled_by"]))
        return self.says(200, status="cancelled" if self.stops else "running", run_id=run_id, **self.receipt)

    def says(self, code, /, **body):
        answer = requests.Response()
        answer.status_code, answer.raw = code, urllib3.HTTPResponse(io.BytesIO(json.dumps(body).encode()), status=code, preload_content=False)
        return answer

    def balance(self):
        return PointsService.get_balance(self.user)["balance"]

    def order(self):
        answer = self.press(self.user)
        self.assertEqual((answer.status_code, self.balance()), (202, self.had - self.price), answer.data)
        return self.run_of(answer.data["run_id"])

    def run_of(self, name):
        """The only run there is. Its name changes once the writer has given it one."""
        run = ContentFactoryRun.objects.get(organization=self.organization)
        self.assertIn(name, (run.run_id, run.run_request["client_request_id"]))
        return run

    def stop(self, run):
        answer = self.post(f"vibe-marketing/runs/{run.run_id}/cancel", {})
        self.assertEqual((answer.status_code, answer.data["status"]), (202, "cancelled"), answer.data)
        return run

    def minute(self, **later):
        """What the server does every minute."""
        cache.clear()
        now = timezone.now() + timedelta(**later)
        process_dispatch_outbox(now=now)
        runs.collect(now)
        _settle_sweep_refunds(limit=20)

    def assertStopped(self, run, says="Refunded {} points."):
        run = self.run_of(run.run_id)
        journey = project_founder_journey(self.organization, user=self.user, company=self.company, run_id=run.run_id)
        self.assertEqual((run.status, journey["headline"], journey["body"]), ("cancelled", "You stopped this article", says.format(self.price)))
        self.assertEqual((self.balance(), Ledger.objects.filter(kind="REFUND").count()), (self.had, 1))
        self.assertEqual(self.get(f"vibe-marketing/runs/{run.run_id}").data["status"], "cancelled")

    def test_the_points_come_back_although_the_writer_is_away_and_it_is_told_later(self):
        run = self.order()
        self.is_ = "away"
        self.stop(run)
        self.minute()
        self.assertStopped(run)
        self.is_ = "here"
        for _ in range(3):
            self.minute()
        self.assertEqual(self.stops, [(run.run_id, "owner_cancelled", "owner")], "once, and it isn't asked again after that")
        self.assertStopped(run)

    def test_a_writer_that_has_no_such_run_is_asked_once(self):
        run = self.order()
        self.orders.clear()
        self.stop(run)
        self.minute()
        self.assertStopped(run)
        self.is_ = "away"
        self.minute()
        self.assertFalse(ContentFactoryRun.objects.filter(result__article_terminal_refund__writer_knows=False).exists())

    def test_an_order_that_never_arrived_is_not_sent_once_it_was_stopped(self):
        self.is_ = "away"
        run = self.stop(self.order())
        self.minute(hours=1)
        self.assertStopped(run)
        self.is_ = "here"
        for hours in (2, 3):
            self.minute(hours=hours)
            self.assertStopped(run)
        self.assertEqual((self.orders, self.stops), ({}, []))

    def lost_answer(self, then):
        """The writer has the order, and nobody here knows its name for it when its founder stops it."""
        self.is_ = "deaf"
        run = self.order()
        self.assertEqual(run.run_id, run.run_request["client_request_id"])
        self.is_ = "here"
        self.stop(run)
        then(run)
        for _ in range(2):
            self.minute(hours=1)
        self.assertStopped(run)
        self.assertEqual(self.stops, [(self.orders[run.run_id], "owner_cancelled", "owner")])

    def test_an_order_whose_answer_got_lost_stays_stopped_when_it_is_found(self):
        self.lost_answer(then=lambda run: None)

    def test_an_order_whose_answer_got_lost_stays_stopped_when_its_first_report_comes(self):
        self.lost_answer(then=lambda run: self.assertEqual(views.bind_portable_dispatch_snapshot(remote_run_id=self.orders[run.run_id], payload={
            "domain": run.domain, "workflow": "direct_generate", "status": "running", "run_request": run.run_request}).pk, run.pk))

    def test_an_order_whose_answer_got_lost_stays_stopped_when_its_points_came_back_before_it_is_found(self):
        self.lost_answer(then=lambda run: _settle_sweep_refunds(limit=20))

    def test_an_order_that_the_writer_refused_stays_stopped_when_its_page_asks_for_it(self):
        self.is_ = "deaf"
        run = self.order()
        self.is_, self.orders = "here", {run.run_id: None}
        self.stop(run)
        self.assertEqual(self.get(f"vibe-marketing/runs/{run.run_id}").data["status"], "cancelled")
        self.minute()
        self.assertStopped(run)
        self.assertEqual(self.stops, [])

    def test_a_page_that_knows_an_article_only_by_the_name_of_its_order_can_stop_it(self):
        self.is_ = "deaf"
        first = self.order().run_id
        self.is_ = "here"
        self.minute(minutes=5)
        run = self.run_of(first)
        self.assertEqual(run.run_id, self.orders[first])
        answer = self.post(f"vibe-marketing/runs/{first}/cancel", {})
        self.assertEqual((answer.status_code, answer.data["status"], answer.data["runId"]), (202, "cancelled", run.run_id), answer.data)
        self.assertEqual([stop[0] for stop in self.stops], [run.run_id])
        self.minute()
        self.assertStopped(run)
        self.assertEqual(self.post("vibe-marketing/runs/no-such-article/cancel", {}).status_code, 404)

    def test_a_stop_while_the_order_is_on_its_way(self):
        self.meanwhile = lambda: self.stop(ContentFactoryRun.objects.get(organization=self.organization))
        answer = self.press(self.user)
        self.assertEqual((answer.status_code, answer.data["status"]), (202, "cancelled"), answer.data)
        self.minute(minutes=5)
        run = self.run_of(answer.data["run_id"])
        self.assertStopped(run)
        self.assertEqual(self.stops, [(run.run_id, "owner_cancelled", "owner")])

    def test_its_topic_is_free_again_when_we_stop_an_article_that_gave_no_sign_of_life(self):
        run, silent = self.order(), timezone.now() - timedelta(hours=1)
        topic = ResearchedKeyword.objects.get(organization=self.organization, status="in_progress")
        ContentFactoryRun.objects.filter(pk=run.pk).update(
            status="running", updated_at=silent, result={"reconciliation_recovery": {"requested_at": silent.isoformat()}})
        self.receipt = {"article_cancellation_v1": EntitlementFixture.stop_receipt(run), "last_progress_at": silent.isoformat()}
        run_content_factory_reconciliation_sweep()
        self.assertEqual(self.stops, [(run.run_id, "worker_heartbeat_lost", "system")])
        topic.refresh_from_db()
        self.assertEqual(topic.status, "pending")

    @override_settings(ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True)
    def test_a_free_article_is_free_again_unless_it_was_being_written(self):
        for step, free in (("queued", True), ("assemble_article", False)):
            with self.subTest(step):
                answer = self.press(self.user, expectedCostPoints=0)
                run = ContentFactoryRun.objects.get(run_id=answer.data["run_id"])
                ContentFactoryRun.objects.filter(pk=run.pk).update(status="running", current_step=step)
                self.is_ = "away"
                self.stop(run)
                self.minute()
                self.is_ = "here"
                self.assertIs(entitlement_state(self.organization, self.user)["free"], free)
                run.refresh_from_db()
                self.assertEqual((runs.unwritten.points(run)["state"], self.balance()), ("no_charge", self.had))
