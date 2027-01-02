"""What a startup may ask for and what it costs, without a database or network."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from rest_framework.response import Response

from content_factory.activation import OLDER_APPS, article_capabilities
from content_factory.billing import get_content_factory_research_cost_points
from content_factory import vibe_marketing_views as views


class ArticleCapabilitiesTests(SimpleTestCase):
    def test_older_apps_get_one_answer(self):
        """Whatever a website looks like: those apps ask GitHub questions that nobody has to answer any more."""
        for domain in ("", "example.test"):
            told = article_capabilities(domain=domain)
            self.assertEqual({key: told[key] for key in OLDER_APPS}, OLDER_APPS)
            self.assertEqual((told["version"], told["reasonCode"]), (1, "github_required"))
            self.assertEqual((told["canResearch"], told["canGeneratePortableDraft"]), (bool(domain), bool(domain)))

    def test_what_is_free_costs_nothing(self):
        prices = article_capabilities(domain="example.test")["prices"]
        self.assertGreater(prices["article"], 0)
        self.assertEqual((prices["research"], prices["automationResearch"]), (4 * prices["researchTopic"], 3 * prices["researchTopic"]))
        state = {"version": 1, "status": "available", "free": True, "attempts_used": 0, "attempts_allowed": 3,
                 "topic_batch_free": True, "run_id": "", "limit": ""}
        free = article_capabilities(domain="example.test", first_article=state)
        self.assertEqual((free["prices"]["article"], free["prices"]["research"], free["prices"]["researchTopic"]), (0, 0, 0))
        self.assertEqual(free["prices"]["islandResearch"], prices["islandResearch"])
        self.assertEqual((free["firstArticle"]["free"], free["firstArticle"]["deliveryMode"]), (True, "content_only"))


class ActivationAdmissionTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=1, id=1, email="synthetic@example.test")
        self.context = SimpleNamespace(organization=SimpleNamespace(id=1, pk=1, domain="example.test"),
                                      profile=SimpleNamespace(user=self.user), company=SimpleNamespace(pk="company-1"))
        self.request = SimpleNamespace(headers={}, data={}, user=self.user)

    def test_all_research_entry_points_charge_and_queue_without_a_connected_website(self):
        cfg = SimpleNamespace(github_repo="", connected_slack_user_id="founder-1", pillar_strategy={}, website_connection=None)
        for data in ({}, {"customTopicTitle": "Culture"}, {"contentIslandSlug": "culture"}):
            request = SimpleNamespace(headers={}, data=data, user=self.user)
            run = SimpleNamespace(run_id="research-1", status="queued")
            with self.subTest(data=data), \
                 patch("integrations.services.daily_research_policy.record_engagement") as engagement, \
                 patch.object(views, "_resolve_context_or_response", return_value=(self.context, None)), \
                 patch.object(views, "_get_config", return_value=cfg), \
                 patch.object(views, "founder_actor_id_for_user", return_value="founder-1"), \
                 patch("content_factory.editorial_catalog.discovery_audience_context", return_value=None), \
                 patch("content_factory.custom_islands.resolve_island_discovery_scope", return_value={"name": "Culture", "keyword": "culture", "icon_key": "default", "color_key": "green", "context": {}}), \
                 patch.object(views, "_charge_roo_points_for_content_island_topic_generation", return_value=(self.user, {"client_request_id": "stable-id"}, None)) as charge, \
                 patch.object(views, "_queue_content_factory_run", return_value=run) as queue, \
                 patch.object(views, "_run_start_payload", return_value={"runId": "research-1"}):
                response = views.VibeMarketingDiscoveryView().post(request)
                self.assertEqual(response.status_code, 202)
                charge.assert_called_once()
                self.assertEqual(charge.call_args.kwargs["payload"]["requested_topic_count"], 4)
                self.assertIsNotNone(queue.call_args.kwargs["billing_refund_context"])
                if data.get("customTopicTitle"):
                    engagement.assert_called_once_with(self.context.organization, resume=False)

    def test_changed_quote_is_rejected_before_charge(self):
        request = SimpleNamespace(headers={}, data={"expectedCostPoints": 1}, user=self.user)
        with patch.object(views, "charge_content_factory_topic_generation_for_user") as spend:
            response = views._charge_roo_points_for_content_island_topic_generation(request, context=self.context, payload={"requested_topic_count": 4})[-1]
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["costPoints"], 4)
        spend.assert_not_called()

    def test_research_retry_uses_same_scoped_ledger_and_dispatch_key(self):
        request = SimpleNamespace(headers={}, data={"clientRequestId": "retry-1", "expectedCostPoints": 4}, user=self.user)
        charged = Mock(return_value=(self.user, SimpleNamespace(id=12), 4))
        payloads = [{"requested_topic_count": 4}, {"requested_topic_count": 4}]
        with patch.object(views, "charge_content_factory_topic_generation_for_user", charged), \
             patch.object(views, "founder_actor_id_for_user", return_value="founder-1"), \
             patch.object(views, "_roo_points_balance_for_user", return_value=10):
            for payload in payloads:
                self.assertIsNone(views._charge_roo_points_for_content_island_topic_generation(request, context=self.context, payload=payload)[-1])
        self.assertEqual(payloads[0]["client_request_id"], payloads[1]["client_request_id"])
        self.assertEqual(payloads[0]["roo_points_cost"], 4)
        self.assertLessEqual(len(payloads[0]["client_request_id"]), 100)
        self.assertEqual(get_content_factory_research_cost_points("example.test", 8), 8)
        self.assertEqual(get_content_factory_research_cost_points("mlai.au", 8), 0)


class ActivationRequestAndLegacyTests(SimpleTestCase):
    def test_what_a_finished_island_research_found_is_kept(self):
        result = views._run_result_from_remote({"result": {"message": "Complete"},
            "island_research": True, "suggested_islands": [{"id": "proposal"}]})
        self.assertTrue(result["island_research"])
        self.assertEqual(result["suggested_islands"], [{"id": "proposal"}])

    def test_only_who_may_write_for_the_startup_has_an_article_written(self):
        from integrations.services import article_generation as service
        user, asked = SimpleNamespace(pk=7), {"delivery_mode": "content_only", "delivery_mode_confirmed": True}
        with patch.object(service, "_validate_authenticated_content_factory_actor"), \
             patch.object(views, "_get_config", side_effect=lambda organization: f"settings of {organization}"), \
             patch("content_factory.paid_article_commands.portable_member_context", return_value=None), \
             patch("content_factory.activation.founder_context_for_domain", return_value=SimpleNamespace(organization="theirs")) as founder:
            self.assertEqual(service.require_article_activation(domain="example.test", actor_id="mlai_user:7", user=user,
                article_request=asked), "settings of theirs")
            founder.side_effect = PermissionError("This founder does not own the selected startup website.")
            with self.assertRaises(service.ArticleGenerationError) as refused:
                service.require_article_activation(domain="example.test", actor_id="mlai_user:7", user=user, article_request=asked)
            self.assertIn("does not own", str(refused.exception))
            # A way of asking from before that wants the article written into a website's code.
            founder.reset_mock()
            for older in ({}, {"delivery_mode": "content_only"}, {"delivery_mode": "publish_code", "delivery_mode_confirmed": True}):
                with self.subTest(older), self.assertRaises(service.ArticleGenerationError) as refused:
                    service.require_article_activation(domain="example.test", actor_id="mlai_user:7", user=user, article_request=older)
                self.assertEqual(str(refused.exception), "Open MLAI Chat to write this article.")
            founder.assert_not_called()

    def test_only_a_clear_yes_counts_as_the_choice_to_write_it_here(self):
        from content_factory.portable_drafts import explicit_portable_request
        for yes in (True, "true", "1"):
            self.assertTrue(explicit_portable_request({"delivery_mode": "content_only", "delivery_mode_confirmed": yes}))
        for no in (False, "false", "0", None, "", {}, []):
            self.assertFalse(explicit_portable_request({"delivery_mode": "content_only", "delivery_mode_confirmed": no}))
        self.assertFalse(explicit_portable_request({"delivery_mode": "content_only", "delivery_mode_confirmed": True,
                                                    "resolved_delivery_mode": "publish_code"}))

    def test_unauthenticated_request_stops_before_context_resolution(self):
        from rest_framework.test import APIRequestFactory
        from rest_framework.permissions import IsAuthenticated
        request = APIRequestFactory().post("/api/v1/vibe-marketing/article", {}, format="json")
        with patch.object(views, "_resolve_context_or_response") as resolver:
            response = views.VibeMarketingArticleView.as_view(authentication_classes=[], permission_classes=[IsAuthenticated])(request)
        self.assertEqual(response.status_code, 403)
        resolver.assert_not_called()

    def test_legacy_article_charge_uses_gate_before_ledger_query(self):
        from integrations.services import article_generation as service
        error = service.ArticleGenerationError("Finish setup")
        with patch.object(service, "require_article_activation", side_effect=error), \
             patch("roo.services.PointsService.spend") as spend, \
             patch.object(service.ContentFactoryJob.objects, "filter") as jobs:
            with self.assertRaises(service.ArticleGenerationError):
                service._charge_content_factory_user(user=SimpleNamespace(pk=1), created_by_slack_id="founder-1",
                    article_request={"client_request_id": "attempt"}, resolved_domain="example.test")
        spend.assert_not_called()
        jobs.assert_not_called()

    def test_legacy_topic_charge_checks_quote_before_ledger_write(self):
        from integrations.services import article_generation as service
        with patch.object(service, "_validate_authenticated_content_factory_actor"), \
             patch("roo.services.PointsService.spend") as spend, \
             patch("roo.models.Ledger.objects.filter") as ledger:
            for value in (1, 4.0, "4", True):
                with self.subTest(value=value), self.assertRaises(service.ArticleGenerationError) as failure:
                    service.charge_content_factory_topic_generation_for_user(user=SimpleNamespace(pk=1), actor_id="founder-1",
                        article_request={"client_request_id": "attempt", "requested_topic_count": 4, "expectedCostPoints": value},
                        resolved_domain="example.test")
                self.assertEqual(failure.exception.payload["code"], "roo_points_quote_changed")
        spend.assert_not_called()
        ledger.assert_not_called()

    def test_empty_research_refund_matches_current_points_service_signature(self):
        from content_factory.island_research import refund_empty_or_failed_research
        from roo.services import PointsService
        payer = SimpleNamespace(pk=1)
        charge = SimpleNamespace(idempotency_key="content_factory:topic_generation:charge:retry", user=payer, delta=-1, source="CONTENT_FACTORY", created_by_slack_id="founder-1", reference_id="retry")
        run = SimpleNamespace(status="completed", domain="example.test", run_request={"island_research_brief": {"subject": "Culture"},
            "client_request_id": "retry"}, result={"island_research": True, "suggested_islands": []}, save=Mock())
        with patch("roo.models.Ledger.objects.select_related") as ledger, patch.object(PointsService, "refund", autospec=True) as refund:
            ledger.return_value.filter.return_value.first.return_value = charge
            refund_empty_or_failed_research(run)
            refund_empty_or_failed_research(run)
        refund.assert_called_once()
        self.assertEqual(refund.call_args.kwargs["delta"], 1)
        self.assertEqual(refund.call_args.kwargs["idempotency_key"], "content_factory:topic_generation:refund:retry")


class PulseSourceAdmissionTests(SimpleTestCase):
    def setUp(self):
        from community_chat.startups.views import GenerateView
        self.view = GenerateView()
        self.view.company = SimpleNamespace(organization=SimpleNamespace(pk=2))
        self.user = SimpleNamespace(pk=1)

    def test_stale_cached_status_cannot_replace_the_durable_all_source_barrier(self):
        from vibe_raising.views import VibeRaisingEmailDraftStartView
        for row in ({"key": "gmail", "status": "reauth_required", "selected": False},
                    {"key": "google_analytics", "status": "connected", "selected": False, "usableForUpdates": False},
                    {"key": "gmail", "status": "syncing", "selected": True},
                    {"key": "gmail", "status": "connected", "selected": True, "available": False},
                    {"key": "gmail", "status": "connected", "selected": True, "usableForUpdates": False}):
            request = SimpleNamespace(headers={}, user=self.user, data={"inputSources": [row["key"]], "manualSummary": "Founder notes"})
            with self.subTest(row=row), patch("integrations.services.external_connectors.serialize_source_status", return_value={"sources": [row]}) as cached, \
                 patch.object(VibeRaisingEmailDraftStartView, "post", return_value=Response({}, status=201)) as generate:
                response = self.view.post(request)
                self.assertEqual(response.status_code, 201)
                generate.assert_called_once_with(request)
                cached.assert_not_called()
                self.assertEqual(request.data["inputSources"], [row["key"]])

    def test_explicit_source_exclusion_preserves_notes_only_and_usable_sources(self):
        from vibe_raising.views import VibeRaisingEmailDraftStartView
        for data in ({"inputSources": [], "manualSummary": "Founder notes"},
                     {"inputSources": ["gmail"], "manualSummary": "Founder notes"}):
            request = SimpleNamespace(headers={}, user=self.user, data=data)
            with self.subTest(data=data), patch("integrations.services.external_connectors.serialize_source_status", return_value={"sources": [
                    {"key": "gmail", "status": "connected", "selected": True, "enabled": False}]}), \
                 patch.object(VibeRaisingEmailDraftStartView, "post", return_value=Response({}, status=202)) as generate:
                self.assertEqual(self.view.post(request).status_code, 202)
                generate.assert_called_once_with(request)


class GitHubEntryTests(SimpleTestCase):
    """What the list of connections says about GitHub: whether it lets us in, and what is left to do."""

    def entry(self, *, website=None, installations=(), organization=True, configured=True):
        from community_chat.startups import website_connections as sources
        company = SimpleNamespace(organization=SimpleNamespace(pk=2) if organization else None)
        key = "set" if configured else ""
        with patch.object(sources.OrganizationContentConfig.objects, "filter") as configs, \
             patch.object(sources, "google_connection_for_org", return_value=None), \
             patch.object(sources, "is_provider_configured", return_value=False), \
             patch.object(sources, "user_github_installations", return_value=list(installations)), \
             self.settings(GITHUB_OAUTH_CLIENT_ID=key, GITHUB_OAUTH_CLIENT_SECRET=key):
            configs.return_value.first.return_value = SimpleNamespace(website_connection=website)
            row = next(row for row in sources.website_connection_sources(SimpleNamespace(pk=1), company) if row["key"] == "github")
        # A website's code is never a source of the monthly update.
        self.assertEqual((row["usableForUpdates"], row["selected"], row["enabled"]), (False, False, False))
        return row["status"], row["accountLabel"], bool(row["warning"]), row["canConnect"]

    def website(self, state):
        from content_factory.website_models import WebsiteConnection
        return WebsiteConnection(github_repo="founder/site", state=getattr(WebsiteConnection.State, state))

    def test_a_connected_website_says_so(self):
        for state in ("CONNECTED", "PAUSED"):
            self.assertEqual(self.entry(website=self.website(state)), ("connected", "founder", False, True))

    def test_access_that_ended_asks_for_github_again(self):
        self.assertEqual(self.entry(website=self.website("REVOKED")), ("needs_action", "founder", True, True))

    def test_github_without_a_website_points_to_the_website_page(self):
        from datetime import timedelta

        from django.utils import timezone
        from integrations.models import GitHubInstallation

        installed = GitHubInstallation(github_user_name="founder", account_login="their-company")
        expired = GitHubInstallation(github_user_name="former", github_user_token_encrypted="test-only",
                                     github_token_expires_at=timezone.now() - timedelta(minutes=1))
        current = GitHubInstallation(github_user_name="founder", github_user_token_encrypted="test-only",
                                     github_token_expires_at=timezone.now() + timedelta(minutes=5))
        renewable = GitHubInstallation(github_user_name="founder", github_user_token_encrypted="test-only", github_refresh_token_encrypted="test-only",
                                       github_token_expires_at=timezone.now() - timedelta(minutes=1))
        for website in (None, self.website("DISCONNECTED")):
            self.assertEqual(self.entry(website=website), ("not_connected", None, False, True))
            for rows in ([installed], [expired], [installed, expired]):
                self.assertEqual(self.entry(website=website, installations=rows), ("needs_action", None, True, True))
            for signed_in in (current, renewable):
                self.assertEqual(self.entry(website=website, installations=[expired, signed_in]),
                                 ("needs_action", "founder", True, True))

    def test_what_can_not_be_connected_yet_says_why(self):
        self.assertEqual(self.entry(configured=False), ("unavailable", None, True, False))
        self.assertEqual(self.entry(organization=False), ("unavailable", None, True, False))
