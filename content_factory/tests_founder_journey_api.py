"""P1.1: the journey endpoint, over HTTP (IF-P1-03).

The journey replaces the dashboard's parallel reads with one poll, so it must
be cheap to repeat (ETag and 304), stay under the poll bucket for a whole
session, and answer every startup the same way, however old it is.
"""
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import my_startup_journey_views as journey_views
from community_chat.throttles import StartupScopedThrottle
from founder_tools.models import VibeRaisingCompany

from . import founder_journey as journeys
from . import founder_journey_cohort as cohorts
from . import vibe_marketing_views as views
from .founder_journey_testing import (ALL_P1_FLAGS_ON, NAMED_LEGACY_ORGS, make_history_free_org,
                                      make_named_legacy_org, make_new_journey_org)
from .tests_founder_journey_unit import FREE

FLAGS = {**ALL_P1_FLAGS_ON, **FREE}
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "journey-api"},
          "watt_session": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "journey-watt"}}


class ApiFixture:
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(CACHES=LOCMEM))
        cache.clear()
        self.addCleanup(cache.clear)
        self.factory = APIRequestFactory()
        self.enterContext(patch.object(views, "get_content_factory_article_cost_points", return_value=12))
        self.enterContext(patch.object(views, "_roo_points_balance_for_user", return_value=0))
        self.enterContext(patch.object(views, "_topic_selection_candidate_pool", return_value=[]))
        self.allow = patch.object(StartupScopedThrottle, "allow_request", return_value=True)
        self.allow.start()
        self.addCleanup(patch.stopall)

    def call(self, view, user, company, *, method="get", data=None, headers=None):
        request = getattr(self.factory, method)(f"/?company_id={company.pk}", data=data or {}, format="json",
                                                **(headers or {}))
        force_authenticate(request, user=user, token=None)
        response = view.as_view()(request)
        if hasattr(response, "render"):
            response.render()
        return response

    def get_journey(self, built, **headers):
        return self.call(journey_views.FounderJourneyView, built.owner, built.company, headers=headers)


class JourneyEndpointTests(ApiFixture, TestCase):
    @override_settings(**FLAGS)
    def test_a_startup_from_before_gets_the_same_journey(self):
        built = [make_history_free_org()]
        for name in NAMED_LEGACY_ORGS:
            built.append(make_named_legacy_org(name))
            # Domains are unique, so the one without a marker needs its own.
            built.append(make_named_legacy_org(name, marker=False, domain=f"{uuid4().hex[:6]}-{NAMED_LEGACY_ORGS[name]}"))
        for one in built:
            with self.subTest(domain=one.organization.domain):
                response = self.get_journey(one)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual((response.data["cohort"], response.data["contractVersion"]), ("new_journey", 2))
                self.assertIn(response.data["stage"], {"website", "first_article", "writing", "review", "setup",
                                                       "publishing", "done"})
                self.assertRegex(response.data["etag"], r"^[0-9a-f]{32}$")

    @override_settings(**FLAGS)
    def test_a_startup_without_an_organisation_gets_a_passive_journey(self):
        built = make_new_journey_org()
        company = VibeRaisingCompany.objects.create(profile=built.company.profile, name="Early Bird")
        response = self.call(journey_views.FounderJourneyView, built.owner, company)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["companyId"], response.data["next"]["kind"]), (str(company.pk), "add_website"))
        company.refresh_from_db()
        self.assertFalse(cohorts.organization_has_website(company.organization))
        self.assertIsNone(company.organization_id)
        self.call(journey_views.FounderJourneyView, built.owner, company)
        self.assertEqual(VibeRaisingCompany.objects.get(pk=company.pk).organization_id, company.organization_id)

    @override_settings(**FLAGS)
    def test_private_cache_and_owned_company_only(self):
        built = make_new_journey_org()
        response = self.get_journey(built)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response.data["cohort"], "new_journey")
        stranger = make_new_journey_org()
        self.assertEqual(self.call(journey_views.FounderJourneyView, stranger.owner, built.company).status_code, 404)

    @override_settings(**FLAGS)
    def test_directory_summary_is_opt_in_and_invalidates_the_journey_etag(self):
        built = make_new_journey_org()
        summary = {"version": 1, "revision": "d7", "kind": "new", "review": {"state": "awaiting_review"},
                   "release": {"state": "none"}, "progress": {"phase": "prepared", "actor": "manager"},
                   "comparison": {"state": "match"}, "destination": {"list": "https://example.org/studio/news/"}}

        def read(tag):
            return self.call(journey_views.FounderJourneyView, built.owner, built.company,
                             data={"company_id": str(built.company.pk), "directory": "1"},
                             headers={"HTTP_IF_NONE_MATCH": tag})

        with patch("website_adapter.directory.summary_for", return_value=summary) as lookup:
            old = self.get_journey(built)
            self.assertNotIn("directory", old.data)
            lookup.assert_not_called()
            first = read(old["ETag"])
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.data["directory"], summary)
            lookup.assert_called_once_with(built.organization, user=built.owner, company=built.company)
            self.assertEqual(read(first["ETag"]).status_code, 304)
            lookup.return_value = {**summary, "review": {"state": "accepted"}}
            self.assertEqual(read(first["ETag"]).status_code, 200)
            self.assertNotIn("directory", self.get_journey(built, HTTP_IF_NONE_MATCH=first["ETag"]).data)

    @override_settings(**FLAGS)
    def test_etag_is_stable_and_if_none_match_gives_an_empty_304(self):
        built = make_new_journey_org()
        first, second = self.get_journey(built), self.get_journey(built)
        etag = first.data["etag"]
        self.assertRegex(etag, r"^[0-9a-f]{32}$")
        self.assertEqual(first["ETag"], f'"{etag}"')
        self.assertEqual(second.data["etag"], etag)
        self.assertEqual(etag, journeys.etag_for(first.data))
        for header in (f'"{etag}"', f'W/"{etag}"'):
            with self.subTest(header=header):
                response = self.get_journey(built, HTTP_IF_NONE_MATCH=header)
                self.assertEqual((response.status_code, response.content, response["ETag"]), (304, b"", f'"{etag}"'))
        changed = self.get_journey(built, HTTP_IF_NONE_MATCH='"0000"')
        self.assertEqual(changed.status_code, 200)

    @override_settings(**FLAGS)
    def test_the_route_resolves_with_and_without_a_slash(self):
        from django.urls import resolve
        for path in ("/api/v1/my-startup/journey", "/api/v1/my-startup/journey/"):
            self.assertIs(resolve(path).func.view_class, journey_views.FounderJourneyView)

    @override_settings(**FLAGS)
    def test_a_ten_minute_session_never_hits_the_poll_bucket(self):
        self.allow.stop()
        built = make_new_journey_org()
        clock = [10_000.0]
        throttled, etag, elapsed, polls = 0, None, 0.0, 0
        with patch.object(StartupScopedThrottle, "timer", lambda _self: clock[0]):
            while elapsed < 600:
                headers = {"HTTP_IF_NONE_MATCH": f'"{etag}"'} if etag else {}
                response = self.get_journey(built, **headers)
                polls += 1
                if response.status_code == 429:
                    throttled += 1
                    wait_ms = 5000
                else:
                    self.assertIn(response.status_code, (200, 304))
                    if response.status_code == 200:
                        etag, wait_ms = response.data["etag"], response.data["pollAfterMs"]
                # Fastest cadence the client may use (working), whatever the state says.
                wait_ms = min(wait_ms, journeys.POLL_AFTER_MS["working"])
                clock[0] += wait_ms / 1000
                elapsed += wait_ms / 1000
            self.assertEqual(throttled, 0)
            self.assertGreaterEqual(polls, 120)
            # The bucket is real: a burst far faster than pollAfterMs is refused.
            burst = [self.get_journey(built).status_code for _ in range(130)]
        self.assertIn(429, burst)
