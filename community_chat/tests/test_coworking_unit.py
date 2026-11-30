"""DRF contract tests with a mocked domain service; no DB or migrations.

Run: .venv/bin/python -m unittest community_chat.tests.test_coworking_unit
SQL locking and account-token verification belong to the existing integration
suites. These tests use dummy database settings and never load .env.
"""
from datetime import datetime, timezone as datetime_timezone
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="coworking-unit-only", USE_TZ=True, USE_I18N=False,
        DATABASES={"default": {"ENGINE": "django.db.backends.dummy"}},
        REST_FRAMEWORK={"UNAUTHENTICATED_USER": None, "DEFAULT_AUTHENTICATION_CLASSES": []},
    )

from rest_framework.authentication import BaseAuthentication
from rest_framework.test import APIRequestFactory, force_authenticate
from roo.coworking_calendar import CommitteeBookingRequired, CoworkingCalendarUnavailable


class NoSessionAuthentication(BaseAuthentication):
    def authenticate(self, request):
        return None

    def authenticate_header(self, request):
        return "Bearer"


class InsufficientBalanceError(Exception):
    pass


class CoworkingPriceChangedError(ValueError):
    pass


class CoworkingTodayTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.model = Mock()
        self.model.objects.filter.return_value.first.return_value = None
        self.service.quote.return_value = (8, False)
        self.booking = SimpleNamespace(pk="booking-123", points_cost=4, arcade_pass=False)
        self.service.book.return_value = (self.booking, True)
        self.user = SimpleNamespace(pk="member-123", slack_id="UMEMBER", is_authenticated=True)
        self.announce = Mock(return_value=True)
        modules = {}
        for name, attrs in {
            "roo.models": {"CoworkingBooking": self.model},
            "roo.services": {"CoworkingService": self.service,
                             "CoworkingPriceChangedError": CoworkingPriceChangedError},
            "roo.permissions": {"InsufficientBalanceError": InsufficientBalanceError},
            "community_chat.authentication": {"CommunityChatAccountAuthentication": NoSessionAuthentication},
            "community_chat.coworking_announcement": {"announce_booking": self.announce},
        }.items():
            module = ModuleType(name)
            module.__dict__.update(attrs)
            modules[name] = module
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location(
                "community_chat._coworking_test_view",
                Path(__file__).resolve().parents[1] / "coworking_views.py",
            )
            self.views = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.views)
        # Keep real DRF dispatch/permissions; disable only the cache throttle.
        self.view = self.views.CoworkingTodayView.as_view(throttle_classes=[])
        self.factory = APIRequestFactory()
        clock = patch("roo.coworking_calendar.timezone.now", return_value=datetime(
            2026, 9, 10, 23, 30, tzinfo=datetime_timezone.utc))
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        # Dummy DB settings: run on-commit callbacks immediately, as Django
        # does outside an atomic block.
        self.on_commit = patch.object(
            self.views.transaction, "on_commit", side_effect=lambda callback: callback())
        self.on_commit.start()
        self.addCleanup(self.on_commit.stop)

    def request(self, method="get", data=None, authenticated=True):
        request = getattr(self.factory, method)("/coworking/today/", data or {}, format="json")
        if authenticated:
            force_authenticate(request, user=self.user)
        return self.view(request)

    def test_read_is_owner_scoped_and_uses_melbourne_day(self):
        response = self.request(data={"user_id": "someone-else"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {
            "date": "2026-09-11", "status": "available", "booking_id": None,
            "points_cost": 8, "resets_at": "2026-09-12T00:00:00+10:00",
        })
        self.assertEqual(self.model.objects.filter.call_args.kwargs["user"], self.user)
        self.assertEqual(str(self.model.objects.filter.call_args.kwargs["date"]), "2026-09-11")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.service.book.assert_not_called()

    def test_existing_booking_is_restored_without_charging(self):
        self.model.objects.filter.return_value.first.return_value = self.booking
        response = self.request()
        self.assertEqual(response.data["status"], "booked")
        self.assertEqual(response.data["points_cost"], 4)
        self.service.quote.assert_not_called()
        self.service.book.assert_not_called()

    def test_free_day_is_quoted_booked_and_restored_with_zero_cost(self):
        self.service.quote.return_value = (0, True)
        quote = self.request().data
        self.assertTrue(quote["arcade_pass"])
        self.assertEqual(quote["points_cost"], 0)
        self.booking.points_cost = 0
        self.booking.arcade_pass = True
        booked = self.request("post", {"date": quote["date"], "expected_points_cost": 0})
        self.assertEqual(booked.status_code, 201)
        self.assertEqual(self.service.book.call_args.kwargs["expected_points_cost"], 0)
        self.assertTrue(booked.data["arcade_pass"])
        self.assertEqual(booked.data["points_cost"], 0)
        self.model.objects.filter.return_value.first.return_value = self.booking
        self.assertEqual(self.request().data, booked.data)

    def test_bad_quotes_and_stale_free_days_do_not_book(self):
        for price in (None, False, -1, 0.0, "0"):
            response = self.request("post", {"date": "2026-09-11", "expected_points_cost": price})
            self.assertEqual(response.status_code, 400)
        self.service.book.assert_not_called()
        self.service.book.side_effect = CoworkingPriceChangedError("Price changed")
        response = self.request("post", {"date": "2026-09-11", "expected_points_cost": 0})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "booking_price_changed")
        self.announce.assert_not_called()

    def test_book_uses_only_authenticated_identity_and_returns_receipt(self):
        response = self.request("post", {
            "date": "2026-09-11", "slack_user_id": "UOTHER", "user_id": "other",
        })
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["booking_id"], "booking-123")
        self.assertEqual(response.data["status"], "booked")
        args = self.service.book.call_args.kwargs
        self.assertEqual(args["user"], self.user)
        self.assertEqual(args["created_by_slack_id"], "UMEMBER")
        self.assertEqual(str(args["booking_date"]), "2026-09-11")

    def test_duplicate_service_receipt_is_success(self):
        self.service.book.return_value = (self.booking, False)
        response = self.request("post", {"date": "2026-09-11"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["booking_id"], "booking-123")

    def test_no_slack_link_is_required_for_account_booking(self):
        self.user.slack_id = None
        self.assertEqual(self.request("post", {"date": "2026-09-11"}).status_code, 201)
        self.assertEqual(self.service.book.call_args.kwargs["created_by_slack_id"], "")

    def test_failure_never_returns_booked(self):
        for failure, code in [(InsufficientBalanceError(), "insufficient_points"),
                              (ValueError("No availability"), "booking_unavailable")]:
            with self.subTest(code=code):
                self.service.book.side_effect = failure
                response = self.request("post", {"date": "2026-09-11"})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.data["code"], code)
                self.assertNotIn("booking_id", response.data)

    def test_old_missing_or_future_dates_cannot_book(self):
        for day in [None, "2026-09-10", "2026-09-12", "invalid"]:
            with self.subTest(day=day):
                response = self.request("post", {"date": day})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.data["code"], "booking_date_changed")
        self.service.book.assert_not_called()

    def test_daylight_saving_reset_is_local_midnight(self):
        self.clock.return_value = datetime(2026, 10, 3, 15, 30, tzinfo=datetime_timezone.utc)
        response = self.request()
        self.assertEqual(response.data["date"], "2026-10-04")
        self.assertEqual(response.data["resets_at"], "2026-10-05T00:00:00+11:00")

    def test_anonymous_requests_cannot_read_or_book(self):
        for method in ["get", "post"]:
            response = self.request(method, {"date": "2026-09-11"}, authenticated=False)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response["Cache-Control"], "private, no-store")
        self.service.book.assert_not_called()
        self.model.objects.filter.assert_not_called()

    def test_new_booking_is_announced_once_after_commit(self):
        response = self.request("post", {"date": "2026-09-11"})
        self.assertEqual(response.status_code, 201)
        self.announce.assert_called_once_with(self.user, self.booking)

    def test_repeat_or_failed_booking_is_not_announced(self):
        self.service.book.return_value = (self.booking, False)
        self.assertEqual(self.request("post", {"date": "2026-09-11"}).status_code, 200)
        self.service.book.side_effect = InsufficientBalanceError()
        self.assertEqual(self.request("post", {"date": "2026-09-11"}).status_code, 409)
        self.announce.assert_not_called()

    def test_uncovered_day_returns_committee_reason_without_announcement(self):
        self.service.book.side_effect = CommitteeBookingRequired()
        response = self.request("post", {"date": "2026-09-11"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {
            "code": "committee_booking_required",
            "detail": (
                "MLAI coworking at Stone & Chalk requires a committee member on site "
                "on weekends and Melbourne public holidays. "
                "No committee member has booked for that date yet."
            ),
        })
        self.announce.assert_not_called()

    def test_missing_calendar_returns_service_unavailable_without_announcement(self):
        self.service.book.side_effect = CoworkingCalendarUnavailable()
        response = self.request("post", {"date": "2026-09-11"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["code"], "coworking_calendar_unavailable")
        self.announce.assert_not_called()

    def test_success_carries_committee_check_in_flag(self):
        self.booking.committee_check_in_required = True
        response = self.request("post", {"date": "2026-09-11"})
        self.assertEqual(response.status_code, 201)
        self.assertIs(response.data["committee_check_in_required"], True)
        self.announce.assert_called_once_with(self.user, self.booking)

    def test_announcement_failure_never_changes_the_receipt(self):
        self.announce.return_value = False
        response = self.request("post", {"date": "2026-09-11"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "booked")
