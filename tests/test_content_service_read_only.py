"""Pure request/claim/billing tests. No Django setup, DB runner or schema operation."""
import ast
import copy
import importlib
import inspect
import hashlib
import hmac
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as utc_timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from django.conf import settings
if not settings.configured:
    settings.configure(SECRET_KEY="synthetic-contract-key", DEFAULT_CHARSET="utf-8", ROOT_URLCONF=__name__,
        CONTENT_FACTORY_URL="http://worker.invalid", CONTENT_FACTORY_API_KEY="fixture-service-key",
        IS_LOCAL_ENV=True, CONTENT_FACTORY_READ_ONLY=False, REST_FRAMEWORK={"UNAUTHENTICATED_USER": None})
from django.test import RequestFactory, override_settings
from rest_framework.views import APIView, exception_handler
from rest_framework.response import Response
from content_factory.service_capabilities import (ContentServiceReadOnly, require_writable,
    project_capabilities, project_first_article)
from content_factory.service_capability_middleware import ContentServiceCapabilityMiddleware

ROOT = Path(__file__).resolve().parents[1]
urlpatterns = []


def extracted(relative, name, additions=None):
    """Execute the actual source seam without importing its ORM/provider modules."""
    tree = ast.parse((ROOT / relative).read_text())
    node = copy.deepcopy(next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name))
    node.decorator_list = []
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), node], type_ignores=[])
    namespace = {"__name__": "content_factory.contract_test", "__package__": "content_factory",
                 "CONTENT_FACTORY_REQUEST_SOURCE": "synthetic-contract", **(additions or {})}
    exec(compile(ast.fix_missing_locations(module), str(ROOT / relative), "exec"), namespace)
    return namespace[name]


class ContentServiceCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = ContentServiceCapabilityMiddleware(lambda request: None)

    def view(self, name="VibeMarketingArticleView", module="content_factory.vibe_marketing_views", adapted=False):
        called = Mock(return_value=Response({"called": True}))
        base = type(name, (APIView,), {"__module__": module, "post": lambda _self, request: called()})
        if adapted:
            # Exact registered long-alias factory code, with model-free mixin.
            factory = extracted("founder_tools/my_startup/api.py", "startup_view", {"MyStartupViewMixin": type("Mixin", (), {})})
            return factory(base), called
        return base.as_view(), called

    def request(self, view, method="POST", data=None):
        request = self.factory.generic(method, "/local-contract/", json.dumps(data or {}), content_type="application/json")
        refusal = self.middleware.process_view(request, view, (), {})
        return refusal if refusal is not None else view(request)

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_central_admission_before_actual_drf_dispatch_and_generated_mro(self):
        for adapted in [False, True]:
            view, called = self.view(adapted=adapted)
            response = self.request(view)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(json.loads(response.content)["code"], "content_service_read_only")
            self.assertEqual(response["Cache-Control"], "private, no-store")
            called.assert_not_called()

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_lazy_and_alternate_caller_paths_block_before_claims(self):
        lazy = lambda request: self.fail("Lazy target must not execute")
        lazy.lazy_target = ("content_factory.publish_reviewed_draft_views", "PublishReviewedDraftView")
        self.assertEqual(self.request(lazy).status_code, 503)
        for module, name in [("integrations.api_views_content_factory_app", "ContentFactoryAppDailyReplayView"),
                             ("integrations.api_views", "GithubScaffoldView"),
                             ("content_factory.vibe_marketing_views", "VibeMarketingRunCommentsSubmitView"),
                             ("content_factory.vibe_marketing_views", "VibeMarketingRunCommentsAcceptRevisionView"),
                             ("community_chat.my_startup_journey_views", "FirstArticleStartView")]:
            view, called = self.view(name, module)
            self.assertEqual(self.request(view).status_code, 503)
            called.assert_not_called()

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_reads_and_ordinary_profile_consent_preserved(self):
        for module,name in [("founder_tools.views", "FounderToolsProfileView"),
                            ("community_chat.onboarding_views", "CommunityOnboardingView"),
                            ("content_factory.company_billing", "CompanyBillingView"),
                            ("content_factory.founder_draft_views", "FounderDraftCopiedView"),
                            ("content_factory.vibe_marketing_views", "VibeMarketingRunCommentsView"),
                            ("content_factory.vibe_marketing_views", "VibeMarketingRunCommentDetailView")]:
            view,_ = self.view(name,module)
            self.assertIsNone(self.middleware.process_view(self.factory.post("/"),view,(),{}))
        for name in ["VibeMarketingArticleReviewView", "FounderDraftDownloadView"]:
            view,_=self.view(name)
            self.assertIsNone(self.middleware.process_view(self.factory.get("/"),view,(),{}))

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_preview_read_refused_but_download_and_options_preserved(self):
        view,_=self.view("ArticlePreviewLeaseProxyView",adapted=True)
        self.assertEqual(self.request(view,"GET").status_code,503)
        ordinary,_=self.view()
        self.assertIsNone(self.middleware.process_view(self.factory.options("/"),ordinary,(),{}))

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_safe_disable_withdrawal_and_local_settings_not_enable_or_external_media(self):
        for name in ["VibeMarketingNotificationChannelDeliveryView", "VibeMarketingResearchAutomationView"]:
            view,_=self.view(name)
            req=self.factory.post("/",json.dumps({"enabled":False}),content_type="application/json")
            self.assertIsNone(self.middleware.process_view(req,view,(),{}))
            self.assertEqual(self.request(view,data={"enabled":True}).status_code,503)
        view,_=self.view("VibeMarketingNotificationChannelDetailView")
        self.assertIsNone(self.middleware.process_view(self.factory.delete("/"),view,(),{}))
        view,_=self.view("VibeMarketingSettingsView")
        req=self.factory.put("/",json.dumps({"name":"Synthetic local company"}),content_type="application/json")
        self.assertIsNone(self.middleware.process_view(req,view,(),{}))
        for payload in [{"dailyDiscoveryEnabled":True},{"authors":[{"avatarUrl":" https://image.invalid/x "}]}]:
            self.assertEqual(self.request(view,"PUT",payload).status_code,503)

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_billing_exception_preserves_typed_nonretryable_capabilities(self):
        try:
            require_writable()
        except ContentServiceReadOnly as error:
            response=exception_handler(error,{})
        self.assertEqual(response.status_code,503)
        self.assertIs(response.data["retryable"],False)
        self.assertIs(response.data["contentService"]["generation"],False)

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_existing_stored_author_photo_can_be_resubmitted_without_external_fetch(self):
        view,_=self.view("VibeMarketingSettingsView")
        with patch.dict("sys.modules", {
            "core.firebase_utils": SimpleNamespace(FIREBASE_STORAGE_BUCKET="synthetic-stored-bucket"),
        }):
            payload={"authors":[{"name":"Synthetic author", "avatarUrl":"https://firebasestorage.googleapis.com/v0/b/synthetic-stored-bucket/o/author-photos%2Fa"}]}
            for candidate in [payload, {"authorsData":json.dumps(payload["authors"])}]:
                request=self.factory.put("/",json.dumps(candidate),content_type="application/json")
                self.assertIsNone(self.middleware.process_view(request,view,(),{}))

    def test_environment_controls_configured_worker_generation(self):
        # Load the real deployment settings in a fresh interpreter for each case.
        base_env = {
            "PATH": os.defpath,
            "PYTHON_DOTENV_DISABLED": "1",
            "DJANGO_SETTINGS_MODULE": "mlai.settings",
            "APP_ENV": "local",
            "DEBUG": "true",
            "SECRET_KEY": "synthetic-contract-key",
            "CONTENT_FACTORY_URL": "http://worker.invalid",
            "CONTENT_FACTORY_API_KEY": "fixture-service-key",
        }
        for value, writable in [(None, True), ("false", True), ("true", False)]:
            with self.subTest(value=value):
                env = base_env.copy()
                if value is not None:
                    env["CONTENT_FACTORY_READ_ONLY"] = value
                result = subprocess.run(
                    [sys.executable, "-c",
                     "from content_factory.service_capabilities import writable; print(writable())"],
                    cwd=ROOT, env=env, capture_output=True, text=True, check=True,
                )
                self.assertEqual(result.stdout.strip(), str(writable))

    @override_settings(CONTENT_FACTORY_URL="http://worker.invalid", CONTENT_FACTORY_API_KEY="fixture-service-key", CONTENT_FACTORY_READ_ONLY=False)
    def test_default_configured_behavior_unchanged(self):
        source={"canGenerateArticle":True,"canGeneratePortableDraft":True}
        card={"available":True,"access":{"canStart":True}}
        self.assertIs(project_capabilities(source),source)
        self.assertIs(project_first_article(card),card)
        require_writable()
        view,_=self.view()
        self.assertIsNone(self.middleware.process_view(self.factory.post("/"),view,(),{}))

    @override_settings(CONTENT_FACTORY_URL="",CONTENT_FACTORY_API_KEY="")
    def test_unconfigured_worker_fails_before_dispatch_and_advertises_unavailable(self):
        with self.assertRaises(ContentServiceReadOnly) as error: require_writable()
        self.assertEqual(str(error.exception.detail["code"]),"content_service_unavailable")
        self.assertFalse(project_capabilities({"canGeneratePortableDraft":True})["canGeneratePortableDraft"])
        view,called=self.view()
        self.assertEqual(self.request(view).status_code,503)
        called.assert_not_called()

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_projection_prevents_no_website_overlay_reenabling_and_first_start(self):
        projected=project_capabilities({"canResearch":True,"canGeneratePortableDraft":True,"canGenerateArticle":True,"canPublishArticle":True})
        self.assertTrue(all(projected[key] is False for key in ["canResearch","canGeneratePortableDraft","canGenerateArticle","canPublishArticle"]))
        card=project_first_article({"available":True,"access":{"canStart":True}})
        self.assertFalse(card["available"]);self.assertFalse(card["access"]["canStart"])
        function=extracted("content_factory/no_website_capabilities.py","apply_no_website_capabilities",{
            "applies":lambda *args:True,"one_line_description":lambda org:"Synthetic description", "NO_WEBSITE_CAPABILITY_REASON":"fixture"})
        self.assertFalse(function({"canGeneratePortableDraft":True},organization=object())["canGeneratePortableDraft"])

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_actual_claim_entitlement_and_billing_source_functions_refuse_before_dependencies(self):
        seams={
          "content_factory/dispatch_outbox.py":["reserve_dispatch","_deliver"],
          "content_factory/paid_article_commands.py":["execute"],
          "content_factory/first_article_commands.py":["claim"],
          "content_factory/first_article_entitlement.py":["reserve_entitlement"],
          "content_factory/content_first_article.py":["start_first_article","switch_topic"],
          "content_factory/vibe_marketing_views.py":["start_article_generation","_charge_roo_points_for_article","_charge_roo_points_for_content_island_topic_generation","_queue_content_factory_run"],
          "content_factory/article_review_billing.py":["reserve_image_charge"],
          "content_factory/website_first_article_billing.py":["reserve_or_wait","consume"],
          "integrations/services/article_generation.py":["_charge_content_factory_user","trigger_article_generation","confirm_topic"],
          "integrations/services/github.py":["scan_github_project"],
          "content_factory/mcp_operations.py":["start","revise","publish"],
        }
        for path,names in seams.items():
            for name in names:
                with self.subTest(path=path,name=name):
                    function=extracted(path,name)
                    arguments={key:None for key,param in inspect.signature(function).parameters.items()
                               if param.default is inspect.Parameter.empty and param.kind not in {param.VAR_KEYWORD,param.VAR_POSITIONAL}}
                    with self.assertRaises(ContentServiceReadOnly): function(**arguments)


class ContentServiceSettlementTests(unittest.TestCase):
    def receiver(self, name, handler):
        from core.permissions import HasRooApiKey
        from rest_framework.permissions import AllowAny
        from rest_framework.parsers import JSONParser
        from rest_framework import status
        source = ast.parse((ROOT / "content_factory/service_views.py").read_text())
        original = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == name)
        # Keep the real authentication declarations and POST method. Only its
        # post-auth lifecycle processor is substituted to avoid ORM/providers.
        body = [copy.deepcopy(node) for node in original.body
                if isinstance(node, ast.FunctionDef) and node.name == "post"
                or isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in
                   {"authentication_classes", "permission_classes", "parser_classes"} for target in node.targets)]
        node = ast.ClassDef(name=name, bases=[ast.Name(id="APIView", ctx=ast.Load())], keywords=[], body=body, decorator_list=[])
        verify = extracted("content_factory/github_webhook.py", "verify_github_signature", {"hmac": hmac, "hashlib": hashlib})
        namespace = {"__name__": "content_factory.service_views", "APIView": APIView, "HasRooApiKey": HasRooApiKey,
                     "AllowAny": AllowAny, "DELIVERY_PARSERS": [JSONParser], "Response": Response,
                     "settings": settings, "status": status, "json": json, "verify_github_signature": verify,
                     "process_github_event": handler, "logger": Mock()}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "real-lifecycle-receiver", "exec"), namespace)
        receiver = namespace[name]
        if name == "ContentFactoryCallbackView":
            receiver._post_admitted_events = lambda _self, data: handler(data)
        return receiver.as_view()

    def dispatch(self, view, body, **headers):
        request = RequestFactory().post("/api/content-factory/callback/", body, content_type="application/json", **headers)
        middleware = ContentServiceCapabilityMiddleware(lambda request: None)
        self.assertIsNone(middleware.process_view(request, view, (), {}))
        return view(request)

    @override_settings(ROO_API_KEY="synthetic-service-key", INTERNAL_API_KEY="", MLAI_API_KEY="", GITHUB_WEBHOOK_SECRET="synthetic-hmac-secret")
    def test_real_lifecycle_receivers_keep_authentication_when_generation_is_unavailable(self):
        for unavailable in ({"CONTENT_FACTORY_READ_ONLY": True}, {"CONTENT_FACTORY_READ_ONLY": False, "CONTENT_FACTORY_URL": ""}):
            with self.subTest(unavailable=unavailable), override_settings(**unavailable):
                handler = Mock(return_value=Response({"settled": True}))
                callback = self.receiver("ContentFactoryCallbackView", handler)
                body = json.dumps({"event": "run_events_v2"})
                for headers in ({}, {"HTTP_X_API_KEY": "incorrect-synthetic-key"}):
                    self.assertEqual(self.dispatch(callback, body, **headers).status_code, 403)
                    handler.assert_not_called()
                self.assertEqual(self.dispatch(callback, body, HTTP_X_API_KEY="synthetic-service-key").status_code, 200)
                handler.assert_called_once_with({"event": "run_events_v2"})
                webhook_handler = Mock(return_value={"updated": 1})
                webhook = self.receiver("ContentFactoryGitHubWebhookView", webhook_handler)
                raw = b'{"action":"closed","synthetic":true}'
                for signature in ("", "sha256=incorrect"):
                    self.assertEqual(self.dispatch(webhook, raw, HTTP_X_HUB_SIGNATURE_256=signature).status_code, 401)
                    webhook_handler.assert_not_called()
                signature = "sha256=" + hmac.new(b"synthetic-hmac-secret", raw, hashlib.sha256).hexdigest()
                self.assertEqual(self.dispatch(webhook, raw, HTTP_X_HUB_SIGNATURE_256=signature, HTTP_X_GITHUB_EVENT="pull_request").status_code, 200)
                webhook_handler.assert_called_once_with("pull_request", {"action": "closed", "synthetic": True})

    @override_settings(CONTENT_FACTORY_READ_ONLY=True)
    def test_receiver_exception_cannot_allow_a_same_named_other_module_or_new_command(self):
        from content_factory.service_capability_middleware import blocked_view
        for module, name in (("content_factory.another_module", "ContentFactoryCallbackView"),
                             ("content_factory.service_views", "ContentFactoryRunControlView")):
            cls = type(name, (APIView,), {"__module__": module})
            self.assertTrue(blocked_view(cls.as_view(), "POST"))

    def refund_fixture(self, *, waiting=False):
        now = datetime(2026, 11, 30, tzinfo=utc_timezone.utc)
        connection = SimpleNamespace(pk=1, generation=1, organization=object())
        parent = SimpleNamespace(pk="parent", state="cancelled", connection=connection,
            receipt={"goal": {"goal_id": "goal"}})
        successor = SimpleNamespace(pk="successor", state="pending", connection=connection,
            payload={"requested_by_user_id": "4"}, save=Mock(),
            receipt={"first_article_billing_wait": {"predecessor_operation_id": "parent", "client_request_id": "original", "payer_user_id": "4"}})
        row = SimpleNamespace(pk="refund", state="pending", attempts=0, next_attempt_at=None, receipt={},
            payload={"goal_operation_id": "parent", "goal_id": "goal"}, connection_id=1, generation=1, save=Mock())
        credits, commits = [], []

        @contextmanager
        def atomic():
            before = list(credits)
            try:
                yield
            except Exception:
                credits[:] = before
                raise
            else:
                commits.append(True)

        class Query:
            def select_for_update(self): return self
            def select_related(self, *args): return self
            def order_by(self, *args): return self
            def filter(self, **kwargs):
                self.identifier = kwargs.get("pk", "successor")
                return self
            def values(self, *args):
                return SimpleNamespace(first=lambda: {"connection_id": 1, "connection__organization_id": 2})
            def first(self):
                return row if self.identifier == "refund" else parent if self.identifier == "parent" else successor if waiting else None

        def credit_original(*_args, **_kwargs):
            if not credits:
                credits.append("original-credit")
            return {"status": "refunded"}

        def reserve_successor(*_args, **_kwargs):
            successor.receipt["first_article_billing"] = {"status": "reserved"}

        reserve = Mock(side_effect=reserve_successor)
        payer = SimpleNamespace(pk=4, is_active=True)
        replacement = extracted("content_factory/website_first_article_billing.py", "reserve_replacement_after_credit", {
            "enabled": lambda _connection: True, "ACTIVE": {"pending", "running", "needs_user"},
            "goals": SimpleNamespace(mapping=lambda value: value or {}),
            "_reservation": lambda *_args: {"status": "refunded", "client_request_id": "original", "payer_user_id": "4", "cost_points": 6},
            "_goal": lambda *_args, **_kwargs: {"consent": {"answers": {"billing": {"expected_points": 6}}}},
            "_deny": lambda: self.fail("Valid original hold authority refused"), "reserve": reserve, "WebsiteAuthorityError": ValueError,
        })
        release = Mock(side_effect=credit_original)
        advance = extracted("content_factory/website_first_article_refunds.py", "advance_refund", {
            "transaction": SimpleNamespace(atomic=atomic), "timezone": SimpleNamespace(now=lambda: now), "timedelta": timedelta,
            "ACTION": "refund", "REFUND_TERMINAL": {"cancelled"}, "goals": SimpleNamespace(mapping=lambda value: value or {}),
            "release": release, "WebsiteAuthorityError": ValueError,
        })
        models = SimpleNamespace(WebsiteConnectionOperation=SimpleNamespace(objects=Query()), WebsiteConnection=SimpleNamespace(objects=Mock()))
        modules = {"content_factory.website_models": models,
            "organizations.models": SimpleNamespace(Organization=SimpleNamespace(objects=Mock())),
            "content_factory.website_first_article_settlement": SimpleNamespace(KEY="settlement", stop_children=Mock()),
            "content_factory.website_first_article_billing": SimpleNamespace(reserve_replacement_after_credit=replacement),
            "content_factory.company_billing": SimpleNamespace(billing_user_for_organization=Mock(return_value=payer))}
        user_model = SimpleNamespace(objects=Mock())
        user_model.objects.filter.return_value.first.return_value = payer
        return SimpleNamespace(now=now, parent=parent, successor=successor, row=row, credits=credits, commits=commits,
            reserve=reserve, release=release, advance=advance, modules=modules, user_model=user_model, atomic=atomic)

    def test_owed_refund_can_complete_without_a_replacement_hold(self):
        for unavailable in ({"CONTENT_FACTORY_READ_ONLY": True}, {"CONTENT_FACTORY_READ_ONLY": False, "CONTENT_FACTORY_URL": ""}):
            with self.subTest(unavailable=unavailable), override_settings(**unavailable):
                fixture = self.refund_fixture()
                with patch.dict(sys.modules, fixture.modules):
                    self.assertEqual(fixture.advance("refund", now=fixture.now), "completed")
                self.assertEqual(fixture.credits, ["original-credit"])
                self.assertEqual(fixture.commits, [True])
                self.assertEqual(fixture.row.receipt["status"], "credited")
                fixture.reserve.assert_not_called()

    def test_waiting_successor_retains_retry_after_credit_and_resumes_one_hold_when_writable(self):
        for unavailable in ({"CONTENT_FACTORY_READ_ONLY": True}, {"CONTENT_FACTORY_READ_ONLY": False, "CONTENT_FACTORY_URL": ""}):
            with self.subTest(unavailable=unavailable):
                fixture = self.refund_fixture(waiting=True)
                with patch.dict(sys.modules, fixture.modules), patch("django.contrib.auth.get_user_model", return_value=fixture.user_model), \
                     patch("django.db.transaction.atomic", side_effect=fixture.atomic):
                    with override_settings(**unavailable):
                        self.assertEqual(fixture.advance("refund", now=fixture.now), "pending")
                        self.assertEqual(fixture.row.receipt["status"], "credited_replacement_pending")
                        self.assertEqual(fixture.row.next_attempt_at, fixture.now + timedelta(minutes=5))
                        self.assertEqual(fixture.credits, ["original-credit"])
                        fixture.reserve.assert_not_called()
                        credited_at = fixture.row.receipt["credited_at"]
                        self.assertEqual(fixture.advance("refund", now=fixture.now + timedelta(minutes=6)), "pending")
                        self.assertEqual(fixture.row.receipt["credited_at"], credited_at)
                        self.assertEqual(fixture.credits, ["original-credit"])
                        fixture.reserve.assert_not_called()
                    with override_settings(CONTENT_FACTORY_READ_ONLY=False, CONTENT_FACTORY_URL="http://worker.invalid", CONTENT_FACTORY_API_KEY="fixture-service-key"):
                        self.assertEqual(fixture.advance("refund", now=fixture.now + timedelta(minutes=12)), "completed")
                        self.assertEqual(fixture.row.receipt["status"], "credited")
                        self.assertIsNone(fixture.row.next_attempt_at)
                        self.assertEqual(fixture.credits, ["original-credit"])
                        fixture.reserve.assert_called_once()
                        self.assertIs(fixture.reserve.call_args.kwargs["accepted_quote"], True)
                        self.assertEqual(fixture.advance("refund", now=fixture.now + timedelta(minutes=18)), None)
                        fixture.reserve.assert_called_once()
                        self.assertEqual(fixture.credits, ["original-credit"])


class ContentFactoryCardRemoteFixtureTests(unittest.TestCase):
    def setUp(self):
        self.card_submissions = []

    def submit_card_run(self, url, *, json):
        # Execute the real leaf fixture without importing its ORM-backed suite.
        tree = ast.parse((ROOT / "content_factory/tests_content_first_article.py").read_text())
        fixture = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "CardFixture")
        method = next(node for node in fixture.body if isinstance(node, ast.FunctionDef) and node.name == "submit_card_run")
        namespace = {"deepcopy": copy.deepcopy, "requests": importlib.import_module("requests"),
                     "json_module": globals()["json"], "sha256": hashlib.sha256}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                     "CardFixture.submit_card_run", "exec"), namespace)
        return namespace["submit_card_run"](self, url, json=json)

    def test_shared_card_fixture_returns_real_response_without_external_http(self):
        payload = {"client_request_id": "synthetic-first-request", "delivery_mode": "content_only",
                   "editorial_brief": {"reader_task": "Synthetic approved reader task"}}
        with patch("requests.sessions.Session.request", side_effect=AssertionError("No external HTTP")) as network:
            first = self.submit_card_run("https://first-card.fixture.invalid/api/runs/article", json=payload)
            second = self.submit_card_run("https://first-card.fixture.invalid/api/runs/article", json=payload)
            network.assert_not_called()
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(first.json()["status"], "queued")
        self.assertEqual(first.json()["client_request_id"], payload["client_request_id"])
        payload["editorial_brief"]["reader_task"] = "Changed after dispatch"
        self.assertEqual(self.card_submissions[0]["editorial_brief"]["reader_task"], "Synthetic approved reader task")

    def test_shared_card_fixture_rejects_unexpected_endpoint_and_unscoped_request(self):
        payload = {"client_request_id": "synthetic-first-request", "delivery_mode": "content_only"}
        for url, body in (("https://another.invalid/api/runs/article", payload),
                          ("https://first-card.fixture.invalid/api/runs/setup", payload),
                          ("https://first-card.fixture.invalid/api/runs/article", {"delivery_mode": "content_only"})):
            with self.subTest(url=url), self.assertRaises(AssertionError):
                self.submit_card_run(url, json=body)
        self.assertEqual(self.card_submissions, [])


if __name__ == "__main__":
    unittest.main()
