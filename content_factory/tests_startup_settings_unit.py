"""Settings and logo effects with explicit fake I/O boundaries."""
from io import BytesIO
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import Image
from rest_framework.exceptions import ValidationError

from content_factory import vibe_marketing_views as views


class LogoAndBootstrapTests(SimpleTestCase):
    def setUp(self):
        self.company = Obj(id="company", name="Acme", domain="acme.test", avatar_url="old")
        self.user = Obj(id=7)

    def upload(self):
        data = BytesIO()
        Image.new("RGBA", (512, 512), (10, 20, 30, 128)).save(data, format="PNG")
        return SimpleUploadedFile("crop.png", data.getvalue(), content_type="image/png")

    def test_upload_uses_unique_png_path_and_storage_failure_preserves_old_logo(self):
        view = views.VibeMarketingCompanyAvatarView()
        with patch.object(view, "_company", return_value=(self.company, None)), \
             patch("founder_tools.profile_fields.save_company_branding") as save, \
             patch("core.firebase_utils.upload_file_to_storage", return_value="new-url") as upload:
            for _ in range(2):
                response = view.post(Obj(user=self.user, FILES={"avatar": self.upload()}))
                self.assertEqual(response.status_code, 200)
            paths = [call.args[1] for call in upload.call_args_list]
            self.assertEqual(len(set(paths)), 2)
            self.assertTrue(all(path.startswith("company-avatars/company/") and path.endswith(".png") for path in paths))
            self.assertEqual(upload.call_args.kwargs["content_type"], "image/png")
            save.reset_mock()
            upload.side_effect = RuntimeError("synthetic storage failure")
            with self.assertLogs(views.logger, level="ERROR"):
                self.assertEqual(view.post(Obj(user=self.user, FILES={"avatar": self.upload()})).status_code, 502)
            save.assert_not_called()
            self.assertEqual(self.company.avatar_url, "old")

    def test_remove_calls_canonical_clear_without_storage_upload(self):
        view = views.VibeMarketingCompanyAvatarView()
        with patch.object(view, "_company", return_value=(self.company, None)), \
             patch("founder_tools.profile_fields.save_company_branding") as save:
            self.assertEqual(view.delete(Obj(user=self.user)).status_code, 200)
        save.assert_called_once_with(self.company, self.user, "")

    def test_database_save_failure_returns_retryable_json_for_upload_and_removal(self):
        from django.db import DataError
        view = views.VibeMarketingCompanyAvatarView()
        with patch.object(view, "_company", return_value=(self.company, None)), \
             patch("founder_tools.profile_fields.save_company_branding", side_effect=DataError("synthetic failure")), \
             patch("core.firebase_utils.upload_file_to_storage", return_value="synthetic-logo-url"), \
             self.assertLogs(views.logger, level="ERROR"):
            for method in (view.post, view.delete):
                response = method(Obj(user=self.user, FILES={"avatar": self.upload()}))
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.data["code"], "company_logo_save_failed")
                self.assertIn("Please try again", response.data["detail"])
        self.assertEqual(self.company.avatar_url, "old")

    def test_a_startup_without_a_website_gets_the_same_answer(self):
        request, context = Obj(query_params={"companyId": "selected"}), Obj()
        with patch.object(views, "_resolve_profile_company_or_response", return_value=(Obj(), Obj(domain=""), None)) as resolve, \
             patch.object(views, "_resolve_context_or_response", return_value=(context, None)) as founder, \
             patch.object(views, "_serialize_bootstrap", return_value={"selected": True}) as serialize, \
             patch.object(views, "_timed_vibe_response", side_effect=lambda payload, **kw: payload):
            result = views.VibeMarketingBootstrapView().get(request)
        self.assertTrue(result["selected"])
        resolve.assert_called_once()
        founder.assert_called_once_with(request, require_domain=False)
        serialize.assert_called_once_with(context, request=request, view="summary")

    def test_invalid_timezone_fails_before_company_or_settings_mutation(self):
        with patch.object(views, "_resolve_profile_company_or_response") as resolve, self.assertRaises(ValidationError):
            views.VibeMarketingSettingsView().put(
                Obj(data={"defaultTimezone": "not/a-zone"}))
        resolve.assert_not_called()

    def test_invalid_linkedin_requests_rollback_after_company_update(self):
        company = Obj(name="Acme", domain="acme.test", organization_id=None, save=Mock())
        with patch.object(views, "_resolve_profile_company_or_response", return_value=(Obj(), company, None)), \
             patch.object(views, "apply_company_domain_change"), \
             patch.object(views, "ensure_company_organization", return_value=Obj()), \
             patch.object(views.transaction, "set_rollback") as rollback:
            response = views.VibeMarketingSettingsView._save_settings.__wrapped__(views.VibeMarketingSettingsView(),
                Obj(user=Obj(is_staff=False, is_superuser=False),
                    data={"companyName": "Changed", "companyLinkedInUrl": "https://other.test"}))
        self.assertEqual(response.status_code, 400)
        rollback.assert_called_once_with(True)
