"""Persist the Roo-points billing link from a ContentFactoryJob onto its ContentFactoryRun.

A paid article's run is synced from content-factory without the web `roo_points_*` fields, but the charge
is recorded on the matching ContentFactoryJob. `_merge_job_billing_into_run_request` mirrors that charge
onto the run's run_request at materialization, so the revision flow can verify the payment.
"""
from types import SimpleNamespace

from django.test import TestCase, override_settings

from content_factory.vibe_marketing_views import (
    _create_local_run,
    _merge_job_billing_into_run_request,
    _persist_web_article_billing_to_job,
)

PAID_DOMAIN = "vyavos.com"
RUN = "0f3b5a52-7f0e-4a55-9b0d-2f7f3f6f0a11"


class MergeJobBillingTests(TestCase):
    def _charge_ledger(self, ref):
        from roo.models import Ledger
        return Ledger.objects.create(
            source="CONTENT_FACTORY", kind="SPEND", delta=-6,
            reference_id=ref, idempotency_key=f"content_factory:charge:{ref}",
        )

    def _run(self, run_id, run_request):
        from workflow_runs.models import ContentFactoryRun
        return ContentFactoryRun.objects.create(
            run_id=run_id, workflow="article_generation", domain=PAID_DOMAIN, run_request=run_request,
        )

    def test_mirrors_original_six_point_charge_without_repricing_the_run(self):
        from content_factory.models import ContentFactoryJob
        led = self._charge_ledger("vibe-article-job:abc")
        ContentFactoryJob.objects.create(
            job_id="run-1", slack_user_id="u", domain=PAID_DOMAIN,
            billing_status="charged", billing_amount=6, billing_ledger=led,
            client_request_id="vibe-article-job:abc",
        )
        run = self._run("run-1", {"domain": PAID_DOMAIN, "topic": "X"})

        _merge_job_billing_into_run_request(run)
        run.refresh_from_db()
        rr = run.run_request
        self.assertTrue(rr["roo_points_authorized"])
        self.assertEqual(rr["roo_points_billing_status"], "charged")
        self.assertEqual(str(rr["roo_points_ledger_id"]), str(led.id))
        self.assertEqual(rr["roo_points_cost"], 6)
        self.assertEqual(rr["client_request_id"], "vibe-article-job:abc")
        self.assertEqual(rr["topic"], "X")  # existing run_request data preserved

    def test_does_not_overwrite_existing_authorization(self):
        from content_factory.models import ContentFactoryJob
        led = self._charge_ledger("vibe-article-job:def")
        ContentFactoryJob.objects.create(
            job_id="run-2", slack_user_id="u", domain=PAID_DOMAIN,
            billing_status="charged", billing_amount=6, billing_ledger=led,
        )
        run = self._run("run-2", {"roo_points_authorized": True, "roo_points_ledger_id": "999"})

        _merge_job_billing_into_run_request(run)
        run.refresh_from_db()
        self.assertEqual(run.run_request["roo_points_ledger_id"], "999")  # untouched

    def test_no_job_billing_leaves_run_unchanged(self):
        from content_factory.models import ContentFactoryJob
        ContentFactoryJob.objects.create(job_id="run-3", slack_user_id="u", domain=PAID_DOMAIN)  # no billing
        run = self._run("run-3", {"domain": PAID_DOMAIN})

        _merge_job_billing_into_run_request(run)
        run.refresh_from_db()
        self.assertNotIn("roo_points_authorized", run.run_request)

    def test_missing_job_is_a_noop(self):
        run = self._run("run-4", {"domain": PAID_DOMAIN})
        _merge_job_billing_into_run_request(run)  # no job exists
        run.refresh_from_db()
        self.assertNotIn("roo_points_authorized", run.run_request)


class PersistWebArticleBillingToJobTests(TestCase):
    """The founder-tools web path charges Roo points but only materializes a ContentFactoryRun;
    content-factory then overwrites run_request, stripping the web roo_points_* fields. The charge
    must be stamped onto the durable ContentFactoryJob so the revision flow can verify payment."""

    def _charge_ledger(self, ref):
        from roo.models import Ledger
        return Ledger.objects.create(
            source="CONTENT_FACTORY", kind="SPEND", delta=-6,
            reference_id=ref, idempotency_key=f"content_factory:charge:{ref}",
        )

    def _run(self, run_id):
        from workflow_runs.models import ContentFactoryRun
        return ContentFactoryRun.objects.create(
            run_id=run_id, workflow="article_generation", domain=PAID_DOMAIN,
            slack_user_id="mlai_user:648", status="approval_required", run_request={},
        )

    def _web_payload(self, led, crid="vibe-article-job:web"):
        return {
            "domain": PAID_DOMAIN,
            "client_request_id": crid,
            "roo_points_authorized": True,
            "roo_points_action": "article_generation",
            "roo_points_cost": 6,
            "roo_points_billing_status": "charged",
            "roo_points_ledger_id": str(led.id),
        }

    def test_creates_billing_job_when_callback_run_exists_without_job(self):
        from content_factory.models import ContentFactoryJob
        led = self._charge_ledger("vibe-article-job:web1")
        run = self._run("web-run-1")  # no ContentFactoryJob yet (web path never created one)

        _persist_web_article_billing_to_job(run, self._web_payload(led, "vibe-article-job:web1"))

        job = ContentFactoryJob.objects.get(job_id="web-run-1")
        self.assertEqual(job.billing_status, "charged")
        self.assertEqual(job.billing_ledger_id, led.id)
        self.assertEqual(job.client_request_id, "vibe-article-job:web1")
        self.assertEqual(job.billing_amount, 6)

    def test_stamps_existing_callback_created_job(self):
        from content_factory.models import ContentFactoryJob
        led = self._charge_ledger("vibe-article-job:web2")
        # A content-factory callback created the job first, with no billing (the orphan scenario).
        ContentFactoryJob.objects.create(
            job_id="web-run-2", slack_user_id="u", domain=PAID_DOMAIN,
            request_meta={"publish_stage": "article_review_ready"},
        )
        run = self._run("web-run-2")

        _persist_web_article_billing_to_job(run, self._web_payload(led, "vibe-article-job:web2"))

        job = ContentFactoryJob.objects.get(job_id="web-run-2")
        self.assertEqual(job.billing_status, "charged")
        self.assertEqual(job.billing_ledger_id, led.id)
        self.assertEqual(job.client_request_id, "vibe-article-job:web2")

    def test_does_not_downgrade_already_charged_job(self):
        from content_factory.models import ContentFactoryJob
        real = self._charge_ledger("vibe-article-job:real")
        ContentFactoryJob.objects.create(
            job_id="web-run-3", slack_user_id="u", domain=PAID_DOMAIN,
            billing_status="charged", billing_amount=6, billing_ledger=real,
            client_request_id="vibe-article-job:real",
        )
        run = self._run("web-run-3")
        other = self._charge_ledger("vibe-article-job:other")

        _persist_web_article_billing_to_job(run, self._web_payload(other, "vibe-article-job:real"))

        job = ContentFactoryJob.objects.get(job_id="web-run-3")
        self.assertEqual(job.billing_ledger_id, real.id)  # untouched

    def test_a_charge_that_was_paid_back_stays_paid_back(self):
        """The answer to an order can come after its points went back. Its payload still calls them paid."""
        from content_factory.models import ContentFactoryJob
        from roo.models import Ledger
        led = self._charge_ledger("vibe-article-job:web6")
        back = Ledger.objects.create(source="CONTENT_FACTORY", kind="REFUND", delta=6, refund_of=led,
            reference_id="vibe-article-job:web6", idempotency_key="content_factory:refund:vibe-article-job:web6")
        ContentFactoryJob.objects.create(
            job_id="web-run-6", slack_user_id="u", domain=PAID_DOMAIN,
            billing_status="refunded", billing_amount=6, billing_ledger=back,
            client_request_id="vibe-article-job:web6",
        )
        run = self._run("web-run-6")

        _persist_web_article_billing_to_job(run, self._web_payload(led, "vibe-article-job:web6"))
        _merge_job_billing_into_run_request(run, self._web_payload(led, "vibe-article-job:web6"))

        job = ContentFactoryJob.objects.get(job_id="web-run-6")
        self.assertEqual((job.billing_status, job.billing_ledger_id), ("refunded", back.id))
        self.assertEqual(run.run_request, {})

    def test_no_charge_in_payload_is_a_noop(self):
        from content_factory.models import ContentFactoryJob
        run = self._run("web-run-4")
        _persist_web_article_billing_to_job(run, {"domain": PAID_DOMAIN})  # no roo_points_*
        self.assertFalse(ContentFactoryJob.objects.filter(job_id="web-run-4").exists())

    def test_revision_lineage_resolves_after_stamp(self):
        """End-to-end: after stamping, the revision lineage lookup finds the charge."""
        from content_factory.vibe_marketing_views import _reusable_content_factory_charge_for_run
        led = self._charge_ledger("vibe-article-job:web5")
        run = self._run("web-run-5")
        self.assertIsNone(_reusable_content_factory_charge_for_run(run))  # orphaned before

        _persist_web_article_billing_to_job(run, self._web_payload(led, "vibe-article-job:web5"))

        self.assertEqual(_reusable_content_factory_charge_for_run(run), led.id)


@override_settings(ROO_API_KEY="synthetic-test-key", INTERNAL_API_KEY="synthetic-test-key")
class WorkerReportsBeforeItsAnswerTests(TestCase):
    """The worker's first report makes the run before the answer to our request arrives here. It may not bring a
    payment, so ours goes on the run afterwards. Its later reports repeat what they were sent and must stay welcome."""

    def _paid(self, action, cost, key):
        from roo.models import Ledger
        charge = Ledger.objects.create(source="CONTENT_FACTORY", kind="SPEND", delta=-cost, reference_id=key,
                                       idempotency_key=f"content_factory:{action}:{key}")
        return {"domain": PAID_DOMAIN, "client_request_id": key, "slack_user_id": "mlai_user:648",
                "roo_points_authorized": True, "roo_points_action": action, "roo_points_cost": cost,
                "roo_points_required": cost, "roo_points_balance": 99, "roo_points_billing_status": "charged",
                "roo_points_ledger_id": str(charge.pk)}

    def _report(self, workflow, request, status, **more):
        from tests.website_fixtures import CallbackFixtureClient
        client = CallbackFixtureClient()
        client.credentials(HTTP_X_API_KEY="synthetic-test-key")
        return client.put(f"/api/content-factory/runs/{RUN}/", {
            "run_id": RUN, "workflow": workflow, "domain": PAID_DOMAIN, "slack_user_id": "mlai_user:648",
            "status": status, "current_step": "load_context", "run_request": request, "step_states": {}, **more,
        }, format="json")

    def _start(self, workflow, request):
        self.assertEqual(self._report(workflow, request, "queued").status_code, 201)
        run = _create_local_run(workflow=workflow, domain=PAID_DOMAIN, actor_id="mlai_user:648", payload=request,
                                remote_data={"run_id": RUN, "status": "queued"})
        return run

    def test_research_of_new_islands_is_followed_to_its_end(self):
        request = {**self._paid("content_island_topic_generation", 1, "island-research:one"),
                   "island_research_brief": {"subject": "Native plants"}, "requested_topic_count": 1}
        run = self._start("island_refresh", request)
        self.assertEqual({key: run.run_request.get(key) for key in request if key.startswith("roo_points_")},
                         {key: value for key, value in request.items() if key.startswith("roo_points_")})
        for status, result in (("running", {}), ("completed", {"status": "completed", "island_research": True,
                               "suggested_islands": [{"id": "one", "name": "Coastal gardens"}]})):
            answer = self._report("island_refresh", request, status, result=result)
            self.assertEqual(answer.status_code, 200, answer.content)
        run.refresh_from_db()
        self.assertEqual((run.workflow, run.status), ("island_refresh", "completed"))
        self.assertEqual(run.result["suggested_islands"][0]["name"], "Coastal gardens")

    def test_topic_research_says_what_was_paid_for(self):
        from content_factory.models import ContentFactoryJob
        request = self._paid("content_island_topic_generation", 4, "vibe-research:two")
        run = self._start("auto_discovery", request)
        self.assertEqual((run.run_request["roo_points_action"], run.run_request["roo_points_cost"]),
                         ("content_island_topic_generation", 4))
        self.assertEqual(self._report("auto_discovery", request, "running").status_code, 200)
        job = ContentFactoryJob.objects.get(job_id=RUN)
        self.assertEqual((job.billing_status, job.billing_amount), ("charged", 4))

    def test_a_worker_still_cannot_change_the_payment(self):
        request = self._paid("content_island_topic_generation", 1, "island-research:three")
        run = self._start("island_refresh", request)
        for change in ({"roo_points_cost": 0}, {"roo_points_ledger_id": "999999"}, {"roo_points_action": "article_generation"}):
            answer = self._report("island_refresh", {**request, **change}, "running")
            self.assertEqual(answer.status_code, 409, change)
        run.refresh_from_db()
        self.assertEqual((run.run_request["roo_points_cost"], run.run_request["roo_points_ledger_id"]),
                         (1, request["roo_points_ledger_id"]))
