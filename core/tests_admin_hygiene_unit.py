"""Every registered Django admin page stays usable on production-sized data.

Runs without a database (scripts/test_without_database.py). The production
sweep of 5 Dec 2026 found change pages of 1-4 MB that timed out (full
``<select>`` lists of run steps, keywords and users), a search that raised
``FieldError``, a vector field that 500ed on its change page and Add buttons
on records that can't be added by hand. These tests keep each class fixed.
"""

from django.contrib import admin
from django.test import RequestFactory, SimpleTestCase

from core import admin_hygiene
from core.models import User


def _superuser_request(**params):
    request = RequestFactory().get("/admin/", params)
    user = User(email="owner@example.test", is_superuser=True, is_staff=True, is_active=True)
    user.pk = 1
    request.user = user
    return request


def _registry():
    return sorted(admin.site._registry.items(), key=lambda item: item[0]._meta.label)


class AdminHygieneTests(SimpleTestCase):
    def test_no_admin_renders_a_relation_as_a_full_select(self):
        offenders = []
        for model, model_admin in _registry():
            missing = admin_hygiene.relation_fields_needing_id_inputs(model, model_admin)
            if missing:
                offenders.append(f"{model._meta.label}: {missing}")
            for inline in model_admin.inlines:
                missing = admin_hygiene.relation_fields_needing_id_inputs(inline.model, inline)
                if missing:
                    offenders.append(f"{model._meta.label} inline {inline.__name__}: {missing}")
        self.assertEqual(offenders, [])

    def test_read_only_records_have_no_add_button(self):
        request = _superuser_request()
        offenders = [
            model._meta.label
            for model, model_admin in _registry()
            if admin_hygiene.is_fully_read_only(model, model_admin)
            and type(model_admin).has_add_permission is admin.ModelAdmin.has_add_permission
            and model_admin.has_add_permission(request)
        ]
        self.assertEqual(offenders, [])

    def test_every_admin_search_builds_a_query(self):
        failures = []
        for term in ("zz", "12", "abc-def", "someone@example.test"):
            request = _superuser_request(q=term)
            for model, model_admin in _registry():
                if not model_admin.get_search_fields(request):
                    continue
                try:
                    model_admin.get_search_results(request, model._default_manager.all(), term)
                except Exception as error:  # noqa: BLE001 - report every broken admin at once
                    failures.append(f"{model._meta.label} q={term!r}: {type(error).__name__}: {error}")
        self.assertEqual(failures, [])

    def test_vector_fields_are_never_shown_raw(self):
        from pgvector.django import VectorField

        offenders = []
        for model, model_admin in _registry():
            readonly = set(model_admin.readonly_fields or ())
            shown = readonly | set(model_admin.list_display or ())
            for field in model._meta.fields:
                if isinstance(field, VectorField) and field.name in shown:
                    offenders.append(f"{model._meta.label}.{field.name}")
        self.assertEqual(offenders, [])

    def test_vector_summary_handles_arrays_lists_and_none(self):
        import numpy as np
        from org_memory.admin import _vector_summary

        self.assertEqual(_vector_summary(None), "-")
        self.assertEqual(_vector_summary([1, 2]), "2 dimensions: [1.0000, 2.0000]")
        self.assertTrue(_vector_summary(np.zeros(1536, dtype=np.float32)).startswith("1536 dimensions: [0.0000"))


class PointsAdminAdminConfigTests(SimpleTestCase):
    def test_points_admins_are_removed_not_deleted(self):
        from roo.models import PointsAdmin

        model_admin = admin.site._registry[PointsAdmin]
        request = _superuser_request()
        self.assertFalse(model_admin.has_delete_permission(request))
        actions = model_admin.get_actions(request)
        self.assertNotIn("delete_selected", actions)
        self.assertIn("remove_points_admins", actions)
        self.assertIn("reactivate_points_admins", actions)
        self.assertIn("user", model_admin.raw_id_fields)

    def test_points_account_balances_are_read_only(self):
        from roo.models import PointsAccount

        model_admin = admin.site._registry[PointsAccount]
        balances = [f.name for f in PointsAccount._meta.fields if "balance" in f.name or "debt" in f.name]
        self.assertTrue(balances)
        self.assertEqual([name for name in balances if name not in model_admin.readonly_fields], [])
