"""Actual routed HTTP dispatch and ZIP exporter, with storage/auth collaborators mocked.

SimpleTestCase plus the isolated runner forbids database connections. These are
not genuine OTP/session or live Content Factory integration tests.
"""
from contextlib import ExitStack
from io import BytesIO
from types import SimpleNamespace as Obj
from unittest.mock import patch
from uuid import UUID
from zipfile import ZipFile

from django.http import Http404
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIRequestFactory

from community_chat import my_startup_views as views
from content_factory import founder_draft_views as tools
from founder_tools.my_startup.api import MyStartupAuthentication

COMPANY = "12345678-1234-1234-1234-123456789abc"
PATHS = ("runs/saved-run/article/download", "vibe-marketing/runs/saved-run/article/download")


@override_settings(ARTICLES_DRAFT_TOOLS_ENABLED=True, MY_STARTUP_TEAM_ENABLED=False)
class ArticleDownloadFacadeTests(SimpleTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.user = Obj(pk=7, id=7, is_authenticated=True)
        self.company = Obj(pk=UUID(COMPANY), organization_id=2, organization=Obj(pk=2))
        self.run = Obj(run_id="saved-run", status="completed")
        self.export = {"status": "ready", "markdown": "# Saved article\n", "html": "<h1>Saved article</h1>",
                       "metadata": {"slug": "saved-article"}, "media": []}
        def patched(target, **kwargs):
            return self.stack.enter_context(patch(target, **kwargs))
        self.auth = patched("community_chat.authentication.CommunityChatAccountAuthentication.authenticate",
                            return_value=(self.user, Obj(pk="simulated-chat-session")))
        self.admission = patched("founder_tools.my_startup.api.require_my_startup_access")
        patched("community_chat.throttles.StartupScopedThrottle.allow_request", return_value=True)
        self.scoped_companies = patched("community_chat.my_startup_views.membership.companies_for_user")
        self.company_read = patched("community_chat.my_startup_views.get_object_or_404", return_value=self.company)
        patched("community_chat.my_startup_views.user_may_use_organization", return_value=True)
        patched("content_factory.founder_draft_views.views._resolve_context_or_response",
                return_value=(Obj(organization=self.company.organization, company=self.company), None))
        self.runs = patched("workflow_runs.models.ContentFactoryRun.objects.filter")
        self.runs.return_value.first.return_value = self.run
        self.belongs = patched("content_factory.founder_draft_views.views._run_belongs_to_context", return_value=True)
        self.cohort = patched("content_factory.founder_draft_views.cohort.is_new_journey", return_value=True)
        self.owner = patched("content_factory.founder_draft_views._is_owner", return_value=True)
        self.current = patched("content_factory.founder_draft_views.current_export", return_value=(self.export, None))
        self.fetch = patched("content_factory.founder_draft_views.fetch_image", side_effect=AssertionError("No external image reads"))

    def call(self, suffix=PATHS[0], **headers):
        path = "/api/v1/my-startup/" + suffix
        request = APIRequestFactory().get(path + "?company_id=" + COMPANY,
                                         HTTP_COOKIE="mlai_chat_access=synthetic-test-only", **headers)
        match = resolve(path)
        return match.func(request, **match.kwargs)

    def test_both_client_shapes_and_slashes_keep_their_reviewed_facades(self):
        for path in PATHS:
            for slash in ("", "/"):
                view = resolve("/api/v1/my-startup/" + path + slash).func.view_class
                if path == PATHS[0]:
                    self.assertIs(view, views.ArticleDownloadView)
                else:
                    self.assertEqual(view.__name__, "MyStartupFounderDraftDownloadView")
                    self.assertNotEqual(view, views.ArticleDownloadView)
                self.assertTrue(issubclass(view, tools.FounderDraftDownloadView))
                self.assertEqual(view.authentication_classes, (MyStartupAuthentication,))
        self.assertNotIn((views.ArticleDownloadView.__module__, views.ArticleDownloadView.__name__), views.MEMBER_ACCESS)
        legacy = resolve("/api/v1/vibe-marketing/" + PATHS[0]).func.view_class
        self.assertIs(legacy, tools.FounderDraftDownloadView)
        self.assertNotEqual(legacy.authentication_classes, (MyStartupAuthentication,))

    def test_chat_authenticated_owner_gets_existing_zip_without_legacy_jwt(self):
        for suffix in PATHS:
            response = self.call(suffix)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/zip")
            self.assertEqual(response["Cache-Control"], "private, no-store")
            self.assertIn("saved-article.zip", response["Content-Disposition"])
            with ZipFile(BytesIO(response.content)) as archive:
                self.assertEqual(archive.namelist(), ["article.md", "article.html"])
                self.assertEqual(archive.read("article.md"), b"# Saved article\n")
        self.admission.assert_called_with(self.user)
        self.scoped_companies.assert_called_with(self.user)
        self.company_read.assert_called_with(self.scoped_companies.return_value, pk=COMPANY)
        self.fetch.assert_not_called()

    def test_foreign_explicit_credential_cannot_fall_back_to_chat_cookie(self):
        response = self.call(HTTP_AUTHORIZATION="Bearer synthetic-legacy-jwt")
        self.assertEqual(response.status_code, 401)
        self.auth.assert_not_called()
        self.current.assert_not_called()

    def test_missing_or_revoked_chat_session_never_reaches_exporter(self):
        self.auth.return_value = None
        self.assertEqual(self.call().status_code, 401)
        self.auth.side_effect = AuthenticationFailed("Session revoked")
        self.assertEqual(self.call().status_code, 401)
        self.current.assert_not_called()

    def test_foreign_or_stale_company_and_foreign_run_fail_before_export(self):
        self.company_read.side_effect = Http404
        self.assertEqual(self.call().status_code, 404)
        self.current.assert_not_called()
        self.company_read.side_effect = None
        self.belongs.return_value = False
        self.assertEqual(self.call().status_code, 404)
        self.current.assert_not_called()

    def test_existing_flag_cohort_owner_and_ready_guards_remain_active(self):
        with override_settings(ARTICLES_DRAFT_TOOLS_ENABLED=False):
            self.assertEqual(self.call().status_code, 404)
        self.cohort.return_value = False
        self.assertEqual(self.call().status_code, 404)
        self.cohort.return_value = True
        self.owner.return_value = False
        self.assertEqual(self.call().status_code, 403)
        self.owner.return_value = True
        self.current.return_value = ({"status": "pending"}, None)
        self.assertEqual(self.call().status_code, 409)
