"""A run saved under its request's own key gets the writer's id, whichever of the two comes first."""
from django.test import TransactionTestCase

from organizations.models import Organization
from workflow_runs.models import ContentFactoryRun, ContentFactoryRunStep, ContentFactoryRunStepAttempt
from .dispatch_binding import bind_dispatch_token_run
from .models import ContentFactoryJob


class DispatchTokenBindingTests(TransactionTestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Synthetic binder", domain="binding.example")

    def waiting(self, key="dispatch-token"):
        """The writer's answer got lost, so its run still has our own key."""
        run = ContentFactoryRun.objects.create(run_id=key, organization=self.org, domain=self.org.domain,
            workflow="article_generation", status="blocked", current_step="dispatch_pending",
            slack_user_id="mlai_user:7", run_request={"client_request_id": key})
        ContentFactoryJob.objects.create(job_id=key, domain=self.org.domain, slack_user_id="mlai_user:7",
                                        client_request_id=key, status="queued")
        return run

    def test_a_run_that_the_writer_reported_first_takes_over_what_only_ours_knows(self):
        token = self.waiting()
        target = ContentFactoryRun.objects.create(run_id="the-writer-s-run", organization=self.org,
            domain=self.org.domain, workflow="article_generation", status="running")
        result = bind_dispatch_token_run(client_request_id=token.run_id, remote_run_id=target.run_id)
        self.assertEqual(result.pk, target.pk)
        self.assertFalse(ContentFactoryRun.objects.filter(pk=token.pk).exists())
        target.refresh_from_db()
        self.assertEqual(target.slack_user_id, token.slack_user_id)
        self.assertEqual(target.run_request["client_request_id"], token.run_id)
        self.assertEqual(target.status, "running")
        self.assertTrue(ContentFactoryJob.objects.filter(job_id=target.run_id).exists())

    def test_a_run_that_gets_its_id_keeps_its_row_and_its_steps(self):
        token = self.waiting()
        step = ContentFactoryRunStep.objects.create(run=token, step_key="earlier", attempts=1)
        attempt = ContentFactoryRunStepAttempt.objects.create(step=step, attempt=1, status="completed")
        result = bind_dispatch_token_run(client_request_id=token.run_id, remote_run_id="the-writer-s-run")
        self.assertEqual((result.pk, result.run_id, result.status), (token.pk, "the-writer-s-run", "queued"))
        self.assertTrue(ContentFactoryRunStep.objects.filter(pk=step.pk, run_id=token.pk).exists())
        self.assertTrue(ContentFactoryRunStepAttempt.objects.filter(pk=attempt.pk).exists())
