"""B20: a paused website keeps what it has and takes no write. Connecting again brings it over from the older setup, and what
that one had proven or begun doesn't come back."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from workflow_runs.models import ContentFactoryRun

from . import website_source_sync as source_sync
from .system_stopped_runs import FOLLOWUP_KEY, follow_up, stop_cause
from .tests_live_url_verification import MERGED
from .tests_website_source_carry import CarriedSite
from .website_connections import authority_guard, bind_website, contract_for, summary_for, transition_connection
from .website_contract import WebsiteAuthorityError
from .website_models import WebsiteConnectionTarget

FLAGS = dict(ARTICLES_READY_ON_MERGE_ENABLED=True, ARTICLES_PROOF_CARRY_FORWARD_ENABLED=True)


class LifecycleSite(CarriedSite):
    def setUp(self):
        super().setUp()
        self.owner = self.built.owner
        self.connection.authorized_by = self.owner
        self.connection.save(update_fields=["authorized_by"])
        self.config.publish_targets = [{"target_id": "articles", "verification": {"source_sha": MERGED}}]
        self.config.save(update_fields=["publish_targets"])
        self.run = ContentFactoryRun.objects.create(run_id="in-flight", workflow="confirmed_topic",
            domain=self.built.organization.domain, organization=self.built.organization,
            github_repo=self.connection.github_repo, run_request=contract_for(self.connection), status="running",
            result={"topic": "Synthetic topic"})

    def metadata(self, **overrides):
        return {"repository_id": 777, "github_repo": "banksia/website", "installation_id": "900", "branch": "main", **overrides}

    def reconnect(self, *, head=MERGED, user=None, **metadata):
        with patch("content_factory.website_connections.verify_repository_access", return_value=self.metadata(**metadata)), \
                patch.object(source_sync, "read_head", return_value=head) as read:
            bind_website(self.config, user=user or self.owner, repo="banksia/website", branch="main",
                site_url=self.connection.site_url, reconnect=True, expected=contract_for(self.connection),
                repository_id=777)
        self.connection.refresh_from_db()
        self.config.refresh_from_db()
        self.run.refresh_from_db()
        return read

    def assertComesOver(self, generation, **metadata):
        from website_adapter.models import WebsiteJob
        self.reconnect(**metadata).assert_not_called()
        self.assertEqual((self.connection.state, self.connection.generation, self.connection.verified_sha), ("connected", generation + 1, ""))
        self.assertFalse(WebsiteConnectionTarget.objects.filter(connection=self.connection, generation=self.connection.generation).exists())
        self.assertEqual(self.run.status, "cancelled")
        self.assertEqual(list(WebsiteJob.objects.filter(connection=self.connection).values_list("kind", "state")), [("connect", "queued")])


@override_settings(**FLAGS)
class PauseResumeTests(LifecycleSite, TestCase):
    def test_a_pause_keeps_generation_proof_targets_and_runs(self):
        generation = self.connection.generation
        transition_connection(self.config, action="pause", expected=contract_for(self.connection), idempotency_key="pause-1")
        self.connection.refresh_from_db(); self.config.refresh_from_db(); self.run.refresh_from_db()
        self.assertEqual((self.connection.state, self.connection.generation, self.connection.verified_sha),
            ("paused", generation, MERGED))
        self.assertEqual(self.run.status, "running")
        self.assertEqual(self.config.default_publish_target_id, "articles")
        self.assertTrue(self.config.publish_targets)
        self.assertFalse(summary_for(self.config)["capabilities"]["publishingReady"])
        with self.assertRaises(WebsiteAuthorityError) as refused:
            with authority_guard(contract_for(self.connection), action="publish"):
                self.fail("a paused website accepted a write")
        self.assertEqual(refused.exception.code, "website_publishing_paused")

        self.assertComesOver(generation)

    def test_a_different_installation_is_the_same_website(self):
        transition_connection(self.config, action="pause", expected=contract_for(self.connection), idempotency_key="pause-1")
        self.connection.refresh_from_db()
        self.assertComesOver(self.connection.generation, installation_id="901")
        self.assertEqual(self.connection.installation_id, "901")


@override_settings(**FLAGS)
class RevokeReconnectTests(LifecycleSite, TestCase):
    def revoke(self):
        transition_connection(self.config, action="revoke", expected=contract_for(self.connection), idempotency_key=f"revoke-{self.connection.generation}")
        self.connection.refresh_from_db(); self.config.refresh_from_db(); self.run.refresh_from_db()
        self.assertEqual(self.run.status, "cancelled")
        self.assertEqual(self.config.publish_targets, [])

    def test_reconnect_revives_no_run(self):
        self.revoke()
        self.assertComesOver(self.connection.generation)
        # The founder is offered to start the run again that the revoke stopped.
        self.assertEqual(stop_cause(self.run)["transition"], "revoke")
        self.assertEqual(follow_up(self.run), "notice")
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "cancelled")
        self.assertEqual(self.run.result[FOLLOWUP_KEY]["decision"], "notice")
