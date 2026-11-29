"""Independent PostgreSQL transactions reproduce the locks shared by readiness and authorization."""
from unittest.mock import patch

from django.db import OperationalError, connection, transaction
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from rest_framework.test import APIRequestFactory

from . import website_readiness
from .tests_website_connections import WebsiteDatabaseFixture
from .website_connections import authority_guard
from .website_views import WebsiteConnectionAuthorizeView


@skipUnlessDBFeature("has_select_for_no_key_update")
class WebsiteReadinessLockTests(WebsiteDatabaseFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.observer = connection.copy()
        self.addCleanup(self.observer.close)

    def lock_row(self, row, mode):
        table = connection.ops.quote_name(row._meta.db_table)
        with self.observer.cursor() as cursor:
            cursor.execute(f"SELECT id FROM {table} WHERE id = %s FOR {mode} NOWAIT", [row.pk])
            self.assertEqual(cursor.fetchone()[0], row.pk)

    def assert_write_blocked(self, row):
        with self.assertRaises(OperationalError) as error:
            self.lock_row(row, 'NO KEY UPDATE')
        self.assertEqual(error.exception.__cause__.sqlstate, "55P03")

    def test_readiness_serializes_the_connection_without_locking_its_organization(self):
        with transaction.atomic():
            website_readiness.record(self.website, trigger="backfill")
            self.lock_row(self.org, "UPDATE")
            self.lock_row(self.website, "KEY SHARE")
            self.assert_write_blocked(self.website)

    def test_authorization_fences_consent_edits_without_blocking_foreign_key_checks(self):
        with authority_guard(self.binding, action="read"):
            for row in (self.org, self.website):
                self.lock_row(row, "KEY SHARE")
                self.assert_write_blocked(row)

    @override_settings(ROO_API_KEY="synthetic-test-key", INTERNAL_API_KEY="synthetic-test-key")
    def test_aborted_authorization_returns_a_retryable_denial_and_rechecks_on_retry(self):
        view = WebsiteConnectionAuthorizeView.as_view()
        request = APIRequestFactory().get("/authorize", self.binding, HTTP_X_API_KEY="synthetic-test-key")
        for state in ("40P01", "40001"):
            with self.subTest(sqlstate=state):
                def abort_guard(*args, **kwargs):
                    with connection.cursor() as cursor:
                        cursor.execute("DO $$ BEGIN RAISE SQLSTATE '" + state + "'; END $$")
                with patch("content_factory.website_views.authority_guard", side_effect=abort_guard):
                    response = view(request)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.data["code"], "CONNECTION_SERVICE_TRANSIENT")
                self.assertIs(response.data["retryable"], True)
                self.assertIs(response.data["allowed"], False)
                self.assertNotIn("github_token", response.data)
        self.assertIs(view(request).data["allowed"], True)
        self.website.generation += 1
        self.website.save(update_fields=["generation"])
        self.assertEqual(view(request).status_code, 409)

    @override_settings(ROO_API_KEY="synthetic-test-key", INTERNAL_API_KEY="synthetic-test-key")
    def test_an_unclassified_operational_error_is_not_a_retryable_denial(self):
        request = APIRequestFactory().get("/authorize", self.binding, HTTP_X_API_KEY="synthetic-test-key")
        with patch("content_factory.website_views.authority_guard", side_effect=OperationalError("unclassified")):
            with self.assertRaises(OperationalError):
                WebsiteConnectionAuthorizeView.as_view()(request)
