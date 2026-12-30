"""What we ask of the writer about one of its runs, and what its answers may change here. No database and no network."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from integrations import http_client

from . import vibe_marketing_views as views


def draft_run():
    return SimpleNamespace(
        pk=1, run_id="synthetic-paid-draft", domain="publisher.example", github_repo="", workflow="article_generation",
        status="failed", run_request={"delivery_mode": "content_only", "delivery_mode_confirmed": True, "saved_article": True},
        result={"generation": 1, "state_version": 3}, refresh_from_db=Mock())


class AskingTheWriterTests(SimpleTestCase):
    def ask(self, answer, **how):
        """Ask for one more try. ``answer`` is what the writer says, or why it can't be reached."""
        with patch.object(views, "_content_factory_remote_config", return_value={
                "enabled": True, "base_url": "https://factory.example", "api_key_configured": True, "is_local_env": True}), \
                patch.object(views, "_content_factory_headers", return_value={}), \
                patch.object(views.http_client, "post", side_effect=[answer]) as self.post:
            return views._call_content_factory_run_action(run_id="synthetic-paid-draft", action="resume", payload={"self_heal_key": "first"}, **how)

    def test_it_is_sent_as_it_is_and_the_writer_s_answer_comes_back(self):
        result = self.ask(SimpleNamespace(status_code=202, content=b"{}", json=lambda: {"status": "queued"}))
        self.assertEqual(result, {"status": "queued"})
        self.assertEqual(self.post.call_args.args[0], "https://factory.example/api/runs/synthetic-paid-draft/resume")
        self.assertEqual(self.post.call_args.kwargs["json"], {"self_heal_key": "first"})

    def test_a_refusal_is_told_apart_from_an_answer_that_got_lost(self):
        refused = self.ask(SimpleNamespace(status_code=409, content=b"{}", text="", json=lambda: {"detail": {"message": "Already finished."}}))
        self.assertEqual((refused["error"], refused["content_factory_status_code"], refused["retryable"]), ("Already finished.", 409, False))
        self.assertTrue(self.ask(SimpleNamespace(status_code=503, content=b"", text="Away", json=lambda: {}))["retryable"])
        lost = self.ask(http_client.RequestException("reset"), transport_errors_are_pending=True)
        self.assertEqual((lost["status"], lost["content_factory_transport_error"]), ("action_pending", True))


class LookingAtTheWriterTests(SimpleTestCase):
    def look(self, run, answer):
        """Whether what the writer says about ``run`` is taken over."""
        with patch.object(views.transaction, "atomic", side_effect=nullcontext), \
                patch.object(views.ContentFactoryRun.objects, "select_for_update"), \
                patch("content_factory.first_article_entitlement.settle_entitlement_for_run"), \
                patch.object(views, "_sync_local_run_from_remote_locked", return_value=run) as taken_over:
            self.assertIs(views._sync_local_run_from_remote(run, answer), run)
        return taken_over.called

    def test_only_what_is_not_older_than_what_we_know(self):
        run = draft_run()
        answer = {"workflow": "confirmed_topic", "domain": run.domain, "status": "failed", "generation": 1, "state_version": 3}
        self.assertTrue(self.look(run, answer))
        self.assertFalse(self.look(run, {**answer, "state_version": 2}))

    def test_nothing_that_claims_to_be_on_a_website(self):
        for claim in ({"result": {"pr_url": "https://github.com/example/site/pull/1"}}, {"delivery_mode": "publish_code"},
                      {"domain": "other.example"}, {"result": {"publish_status": "merged"}}, {"connectionGeneration": 3}):
            with self.subTest(claim):
                self.assertFalse(self.look(draft_run(), {"generation": 2, "state_version": 1, **claim}))
        self.assertTrue(self.look(draft_run(), {"generation": 2, "state_version": 1}))
