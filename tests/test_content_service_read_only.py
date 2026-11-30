"""Pure request/claim/billing tests. No Django setup, DB runner or schema operation."""
import ast
import copy
import importlib
import inspect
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


if __name__ == "__main__":
    unittest.main()
