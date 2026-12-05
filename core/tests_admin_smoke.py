"""Every registered Django admin list, search and add page renders for a superuser.

A read-only sweep of the production admin on 5 Dec 2026 found list, search
and change pages that returned 500. This walks every registered model so a
new admin that can't render fails here instead of in production.
"""

from django.contrib import admin
from django.test import RequestFactory, TestCase
from django.urls import reverse

from core.models import User


class AdminPagesRenderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_superuser(email="owner@example.test", password="x")

    def setUp(self):
        self.client.force_login(self.owner)

    def _get(self, url, failures):
        try:
            response = self.client.get(url)
        except Exception as error:  # noqa: BLE001 - report every broken page at once
            failures.append(f"{url}: {type(error).__name__}: {error}")
            return
        if response.status_code not in (200, 302):
            failures.append(f"{url}: HTTP {response.status_code}")

    def test_every_admin_list_search_and_add_page_renders(self):
        self.maxDiff = None
        request = RequestFactory().get("/admin/")
        request.user = self.owner
        failures = []
        for model, model_admin in sorted(admin.site._registry.items(), key=lambda item: item[0]._meta.label):
            info = (model._meta.app_label, model._meta.model_name)
            # Some admins are hidden or read-only on purpose; a 403 there is correct.
            if model_admin.has_view_or_change_permission(request):
                changelist = reverse("admin:%s_%s_changelist" % info)
                self._get(changelist, failures)
                if model_admin.get_search_fields(request):
                    self._get(f"{changelist}?q=zz", failures)
                    self._get(f"{changelist}?q=12", failures)
            if model_admin.has_add_permission(request):
                self._get(reverse("admin:%s_%s_add" % info), failures)
        self.assertEqual(failures, [])
