"""P1.8 (IF-P1-10): an article is written without the website, whatever state that is in.

Its founder reads and changes it here, and one press puts it on the website later.
So neither the website, nor what a request says about its delivery, nor how long a
startup has been with us, nor an older switch makes a difference to a start. Only
while a website is still being removed the older way, the older rule holds.
"""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from rest_framework.response import Response

from founder_tools.services import FounderCompanyContext

from . import vibe_marketing_views as views
from .founder_journey_cohort import opt_in, read_marker, update_marker
from .founder_journey_testing import ALL_P1_FLAGS_ON, NAMED_LEGACY_ORGS, _connect, make_named_legacy_org, make_new_journey_org
from .portable_drafts import copy_ready_reported_mode
from .website_contract import CONNECTION_FIELDS

START = views.start_article_generation
WITHOUT_V2 = {**ALL_P1_FLAGS_ON, "MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED": False}
WITHOUT_COPY_READY = {**ALL_P1_FLAGS_ON, "ARTICLES_COPY_READY_BEFORE_VERIFICATION_ENABLED": False}
FLAG_SETS = (("all P1 flags on", ALL_P1_FLAGS_ON), ("all P1 flags on minus V2", WITHOUT_V2))
READY = {"canGenerateArticle": True, "reasonCode": "", "reason": "", "nextStep": "articles"}
# The website states that cannot generate an article, as the capabilities report them.
UNREADY_STATES = {
    "setup running": "setup_pr_unmerged",
    "setup failed": "integration_required",
    "setup stopped": "integration_required",
    "unsupported site": "publishing_adapter_required",
    "unbound repository": "repository_required",
    "unverified": "verification_required",
}
OWNER_APPROVAL = {"enabledAt": "2026-10-30T00:00:00+00:00", "enabledBy": 1, "origin": "owner_setup_approval"}


def unready(reason_code):
    return {"canGenerateArticle": False, "reasonCode": reason_code, "reason": "Finish website setup.",
            "nextStep": "articles"}


@contextmanager
def no_guard(scope, *, action):
    yield


def context_for(built):
    company = built.company
    return FounderCompanyContext(profile=company.profile, company=company, organization=built.organization)


def portable_request(built, topic="Copy-ready article"):
    data = {"topic": topic, "deliveryMode": "content_only", "deliveryModeConfirmed": True,
            "deliveryModeExplicit": True}
    connection = built.connection
    if connection is not None:
        # What a client sends for a connected website: its reviewed identity.
        data.update(website_connection_id=str(connection.pk), connection_generation=connection.generation)
    return data


def confirmed_only_request(built, topic="Confirmed-only article"):
    """The same choice with only ``deliveryModeConfirmed``, as some MCP callers send it."""
    data = portable_request(built, topic)
    data.pop("deliveryModeExplicit")
    return data


class _StartHarness:
    """Runs today's start with billing and Content Factory replaced by recorders."""

    def outcome(self, built, data, capabilities):
        """``("refused", code)``, ``("review_draft", mode)`` for the preview upgrade, or ``("started", mode)``."""
        inner = Mock(return_value=Response({"runId": "preview-run"}, status=202))
        queued = Mock(return_value=SimpleNamespace(run_id="copy-run", status="queued"))
        caps = Mock(return_value=capabilities)
        with patch.object(views, "start_article_generation", inner), \
             patch.object(views, "_article_capabilities_for_context", caps), \
             patch.object(views, "_charge_roo_points_for_article", return_value=(built.owner, None, {}, None)), \
             patch.object(views, "_queue_content_factory_run", queued), \
             patch.object(views, "_mark_keyword_in_progress"), \
             patch.object(views, "authority_guard", side_effect=no_guard):
            response = START(user=built.owner, context=context_for(built), data=data)
        self.capability_reads = caps.call_count
        if response.status_code == 409:
            return "refused", response.data.get("code")
        self.assertEqual(response.status_code, 202, response.data)
        if inner.called:
            return "review_draft", inner.call_args.kwargs["data"]["delivery_mode"]
        self.queued_payload = queued.call_args.kwargs["payload"]
        return "started", self.queued_payload.get("delivery_mode")


@override_settings(**ALL_P1_FLAGS_ON)
class NewJourneyCopyReadyTests(_StartHarness, TestCase):
    def setUp(self):
        self.built = make_new_journey_org()
        self.built.connection, self.built.target = _connect(self.built.organization, self.built.config,
                                                            repo="example-new/website")

    def test_every_unready_website_starts_copy_ready_for_article_one_and_two(self):
        for state, reason_code in UNREADY_STATES.items():
            for article in (1, 2):
                with self.subTest(state=state, article=article):
                    result = self.outcome(self.built, portable_request(self.built, f"Article {article}"),
                                          unready(reason_code))
                    self.assertEqual(result, ("started", "content_only"))

    def test_a_paused_website_and_a_saved_repo_alone_also_start_copy_ready(self):
        self.built.connection.state = "paused"
        self.built.connection.save(update_fields=["state"])
        self.assertEqual(self.outcome(self.built, portable_request(self.built), unready("website_publishing_paused")),
                         ("started", "content_only"))
        saved_repo_only = make_new_journey_org()
        saved_repo_only.config.github_repo = "example-saved/website"
        saved_repo_only.config.save(update_fields=["github_repo"])
        for article in (1, 2):
            with self.subTest(article=article):
                self.assertEqual(self.outcome(saved_repo_only, portable_request(saved_repo_only, f"A{article}"),
                                              unready("verification_required")), ("started", "content_only"))

    def test_the_content_factory_request_carries_no_repository_or_connection(self):
        for shape, build in (("explicit", portable_request), ("confirmed only", confirmed_only_request)):
            for operable in (False, True):
                with self.subTest(shape=shape, github_operable=operable):
                    request = self.content_factory_request(build(self.built), github_operable=operable)
                    self.assertEqual((request["delivery_mode"], request["github_repo"]), ("content_only", ""))
                    self.assertIs(request["delivery_mode_explicit"], True)
                    for field in (*CONNECTION_FIELDS, "branch", "app_root"):
                        self.assertNotIn(field, request)

    def test_a_confirmed_only_request_starts_copy_ready_even_with_github_operable(self):
        for operable in (False, True):
            with self.subTest(github_operable=operable), \
                 patch.object(views, "_github_repo_operable", return_value=operable):
                self.assertEqual(self.outcome(self.built, confirmed_only_request(self.built),
                                              unready("verification_required")), ("started", "content_only"))
                self.assertIs(self.queued_payload["delivery_mode_explicit"], True)
                self.assertIs(self.queued_payload["delivery_mode_confirmed"], True)
                # Without "Publish automatically" a verified website stays copy-ready too.
                self.assertEqual(self.outcome(self.built, confirmed_only_request(self.built), READY),
                                 ("started", "content_only"))

    def test_what_a_request_says_about_its_delivery_makes_no_difference(self):
        repository = {"deliveryMode": "review_draft", "deliveryModeExplicit": True, "deliveryModeConfirmed": True}
        for name, request in {"nothing": {}, "a default": {"deliveryMode": "content_only"}, "the repository": repository,
                              "the repository, resolved": {**portable_request(self.built), "resolvedDeliveryMode": "review_draft"}}.items():
            for website, capabilities in (("ready", READY), ("not ready", unready("verification_required"))):
                with self.subTest(says=name, website=website), patch.object(views, "_github_repo_operable", return_value=True):
                    self.assertEqual(self.outcome(self.built, {"topic": "Street trees", **request}, capabilities),
                                     ("started", "content_only"))
                    self.assertEqual(self.queued_payload["github_repo"], "")
                    self.assertIs(self.queued_payload["delivery_mode_explicit"], True)

    def content_factory_request(self, data, *, github_operable=False):
        sent = []
        from requests import RequestException

        def accept(url, json=None, **kwargs):
            sent.append(json)
            return SimpleNamespace(status_code=202, content=b"fixture",
                                   json=lambda: {"run_id": json["client_request_id"], "status": "queued"})

        with patch.object(views, "_article_capabilities_for_context", return_value=unready("setup_pr_unmerged")), \
             patch.object(views, "_charge_roo_points_for_article", return_value=(self.built.owner, None, {}, None)), \
             patch.object(views, "_refresh_article_editorial_payload", return_value=None), \
             patch.object(views, "founder_actor_id_for_user", return_value="mlai_user:new"), \
             patch.object(views, "_content_factory_remote_config", return_value={
                 "enabled": True, "base_url": "https://worker.invalid", "api_key_configured": True, "is_local_env": True}), \
             patch.object(views, "_content_factory_headers", return_value={}), \
             patch.object(views, "_lookup_content_factory_dispatch_by_key", return_value=("pending", {})), \
             patch.object(views, "_github_repo_operable", return_value=github_operable), \
             patch.object(views, "http_client") as http:
            http.RequestException = RequestException
            http.post.side_effect = accept
            response = START(user=self.built.owner, context=context_for(self.built), data=data)
        self.assertEqual(response.status_code, 202, response.data)
        return sent[-1]

    def test_a_verified_website_changes_nothing_with_or_without_publish_automatically(self):
        for chosen in ({}, OWNER_APPROVAL, {**OWNER_APPROVAL, "origin": "opt_in_existing_publisher"}):
            with self.subTest(chosen=chosen):
                if chosen:
                    update_marker(self.built.organization, publish_automatically=chosen)
                self.assertEqual(self.outcome(self.built, portable_request(self.built), READY), ("started", "content_only"))
                # The website isn't asked about, so GitHub is not even probed.
                self.assertEqual(self.capability_reads, 0)

    def test_reported_delivery_mode_is_content_only_until_verified_with_publish_automatically(self):
        config = self.built.config
        config.refresh_from_db()
        self.assertEqual(views._reported_article_delivery_mode(config), "content_only")
        self.built.target.verified_at = None
        self.built.target.save(update_fields=["verified_at"])
        update_marker(self.built.organization, publish_automatically=OWNER_APPROVAL)
        config.refresh_from_db()
        self.assertEqual(views._reported_article_delivery_mode(config), "content_only")
        # Stored settings are never rewritten.
        self.assertEqual(config.article_delivery_mode, "review_draft")
        from django.utils import timezone
        self.built.target.verified_at = timezone.now()
        self.built.target.save(update_fields=["verified_at"])
        config.refresh_from_db()
        self.assertIsNone(copy_ready_reported_mode(config))
        self.assertEqual(views._reported_article_delivery_mode(config), "review_draft")

    def test_the_older_switches_make_no_difference(self):
        for name, flags in (("V2 off", WITHOUT_V2), ("copy-ready off", WITHOUT_COPY_READY)):
            for capabilities in (READY, unready("verification_required")):
                with self.subTest(name, ready=capabilities["canGenerateArticle"]), override_settings(**flags):
                    self.assertEqual(self.outcome(self.built, portable_request(self.built), capabilities), ("started", "content_only"))

    def test_the_older_rule_holds_while_a_website_is_being_removed_the_older_way(self):
        with patch("founder_articles.website.writes_on_new_path", return_value=False):
            self.assertEqual(self.outcome(self.built, portable_request(self.built), READY), ("started", "content_only"))
            update_marker(self.built.organization, publish_automatically=OWNER_APPROVAL)
            self.assertEqual(self.outcome(self.built, portable_request(self.built), READY), ("review_draft", "review_draft"))
            with override_settings(**WITHOUT_COPY_READY):
                self.assertEqual(self.outcome(self.built, portable_request(self.built), unready("verification_required")),
                                 ("refused", "website_preview_required"))


class FromBeforeTests(_StartHarness, TestCase):
    """The five startups from before write the same way as everybody."""

    def write_the_same_way(self, built):
        for request in (portable_request(built), confirmed_only_request(built), {"topic": "No mode"}):
            for capabilities in (READY, unready("verification_required")):
                self.assertEqual(self.outcome(built, request, capabilities), ("started", "content_only"))
                self.assertEqual(self.queued_payload["github_repo"], "")

    def test_the_five_from_before(self):
        for name in NAMED_LEGACY_ORGS:
            for marker in (True, False):
                built = make_named_legacy_org(name, marker=marker, domain=f"{name.replace('_', '-')}-{marker}.example.test")
                for label, flags in (("none", {}), *FLAG_SETS):
                    with self.subTest(name=name, marker=marker, flags=label), override_settings(**flags):
                        self.write_the_same_way(built)

    @override_settings(**ALL_P1_FLAGS_ON)
    def test_one_that_joined_the_new_journey(self):
        built = make_named_legacy_org("talathrive")
        opt_in(built.organization, built.owner)
        marker = read_marker(built.organization)
        self.assertEqual(marker["cohort"], "new_journey")
        self.assertEqual(marker["publishAutomatically"]["origin"], "opt_in_existing_publisher")
        self.write_the_same_way(built)
