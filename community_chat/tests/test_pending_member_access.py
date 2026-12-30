"""P1.3 decision 9: a member awaiting review keeps My startup, never billing or purchases."""

import re
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.models import AccountDeletionRequest, CommunityChatDevice, CommunityMemberProfile
from community_chat.onboarding import onboarding_payload
from community_chat.tests.test_account_profiles import credentials_for
from content_factory.company_billing import CompanyBillingView
from content_factory.founder_journey_testing import (
    ALL_P1_FLAGS_ON, make_named_legacy_org, make_new_journey_org,
)
from founder_tools.my_startup.api import MyStartupViewMixin
from founder_tools.my_startup.purchases import (
    StartupPurchaseCheckoutView, StartupPurchaseCreateView, StartupPurchaseView,
)
from roo.views import CurrentUserPurchaseView

PREFIX = "/api/v1/my-startup/"
ORIGIN = "https://chat.mlai.au"
ON = dict(MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=True)
REFUSAL = {"error": "onboarding_required", "detail": "Complete your community application before joining MLAI Chat."}
GUARDED = (CompanyBillingView, CurrentUserPurchaseView, StartupPurchaseCreateView, StartupPurchaseView,
           StartupPurchaseCheckoutView)
CONVERTER_VALUES = {"uuid": str(uuid.uuid4()), "int": "1", "str": "x", "slug": "x", "path": "x"}


def _walk(patterns, prefix=""):
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, prefix + str(pattern.pattern))
        elif isinstance(pattern, URLPattern):
            yield prefix + str(pattern.pattern), pattern.callback


def _concrete(route):
    return "/" + re.sub(r"<(?:(\w+):)?\w+>", lambda match: CONVERTER_VALUES[match.group(1) or "str"], route)


def guarded_my_startup_paths():
    """Every reachable path whose resolved view is a billing or purchase view of My startup."""
    paths = {}
    for route, callback in _walk(get_resolver().url_patterns):
        if not route.startswith(PREFIX.lstrip("/")):
            continue
        view_class = getattr(callback, "view_class", None)
        if view_class is None or not issubclass(view_class, GUARDED):
            continue
        path = _concrete(route)
        resolved = getattr(resolve(path).func, "view_class", None)
        if resolved is not None and issubclass(resolved, GUARDED) and issubclass(resolved, MyStartupViewMixin):
            paths[path] = resolved
    return paths


@override_settings(
    COMMUNITY_CHAT_SIGNUP_ENABLED=True,
    COMMUNITY_CHAT_ALLOWED_ORIGINS=[ORIGIN, "mlaichat://callback"],
)
class PendingMemberAccessTests(TestCase):
    def setUp(self):
        cache.clear()
        for target, options in (
            ("founder_tools.services.reconcile_user_slack_id_from_email", {}),
            ("requests.sessions.Session.request", {"side_effect": AssertionError("Unexpected external HTTP")}),
        ):
            mock = patch(target, **options)
            mock.start()
            self.addCleanup(mock.stop)

    def member(self, status, email=None, user=None):
        if user is None:
            user = get_user_model().objects.create_user(
                email=email or f"{status}-{uuid.uuid4().hex[:6]}@example.com", email_verified_at=timezone.now())
        CommunityMemberProfile.objects.update_or_create(user=user, defaults=dict(
            status=status, first_name="Priya", last_name="", adult_confirmed_at=timezone.now(), policy_version="v"))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials_for(user).access_token}")
        return user, client

    def read(self, client):
        return client.get(PREFIX + "founder-tools/companies/")

    def call_guarded(self, client, path):
        method = "post" if path.endswith(("purchases/", "checkout/")) or "checkout" in path else "get"
        return getattr(client, method)(path, {}, format="json")

    def test_account_and_onboarding_report_the_live_startup_gate_independently_of_join_flow(self):
        _, client = self.member(CommunityMemberProfile.Status.PENDING)
        for one_step in (False, True):
            for permitted in (True, False):
                with self.subTest(one_step=one_step, permitted=permitted), override_settings(
                    COMMUNITY_CHAT_ONE_STEP_JOIN_ENABLED=one_step,
                    MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=permitted,
                ):
                    for route in ("community_chat_account", "community_chat_onboarding"):
                        result = client.get(reverse(route))
                        state = result.data["onboarding"]
                        self.assertEqual(state["status"], "pending_review")
                        self.assertTrue(state["required"])
                        self.assertIs(state["can_access_my_startup"], permitted)
                        self.assertNotIn("next", result.data)
                        self.assertIn("no-store", result["Cache-Control"])
                    self.assertEqual(self.read(client).status_code, 200 if permitted else 403)

    @override_settings(**ON)
    def test_decisions_override_signup_and_one_step_flags_on_the_same_session(self):
        user, client = self.member(CommunityMemberProfile.Status.PENDING)
        with override_settings(COMMUNITY_CHAT_SIGNUP_ENABLED=False):
            for status in ("pending_review", "approved", "suspended", "rejected", "incomplete"):
                with self.subTest(status=status):
                    CommunityMemberProfile.objects.filter(user=user).update(status=status)
                    state = client.get(reverse("community_chat_onboarding")).data["onboarding"]
                    permitted = status in ("pending_review", "approved")
                    self.assertIs(state["required"], status != "approved")
                    self.assertIs(state["can_access_my_startup"], permitted)
                    self.assertEqual(self.read(client).status_code, 200 if permitted else 403)
                    if not permitted:
                        for path in ("team/join/", "team/requests/", "team/requests/status/"):
                            self.assertEqual(client.post(PREFIX + path, {}, format="json").status_code, 403)
        CommunityMemberProfile.objects.filter(user=user).delete()
        self.assertIs(onboarding_payload(user)["can_access_my_startup"], False)
        with override_settings(COMMUNITY_CHAT_SIGNUP_ENABLED=False):
            self.assertIs(onboarding_payload(user)["can_access_my_startup"], True)
            self.assertEqual(self.read(client).status_code, 200)

    @override_settings(**ON)
    def test_pending_exception_cannot_override_a_deletion_request_or_disabled_account(self):
        user, client = self.member(CommunityMemberProfile.Status.PENDING)
        AccountDeletionRequest.objects.create(
            user=user, scope=AccountDeletionRequest.Scope.CHAT, policy_version="test",
        )
        state = client.get(reverse("community_chat_onboarding")).data["onboarding"]
        self.assertEqual(state["status"], "suspended")
        self.assertTrue(state["deletion_pending"])
        self.assertIs(state["can_access_my_startup"], False)
        for result in (self.read(client), client.post(PREFIX + "team/requests/status/", {}, format="json")):
            self.assertEqual(result.status_code, 403)
            self.assertEqual(result.data["error"], "account_deletion_pending")
        inactive, other = self.member(CommunityMemberProfile.Status.PENDING)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        self.assertIs(onboarding_payload(inactive)["can_access_my_startup"], False)
        self.assertEqual(self.read(other).status_code, 401)

    def test_routes_cover_the_billing_facade_and_all_three_purchase_views(self):
        resolved = set(guarded_my_startup_paths().values())
        for view in (CompanyBillingView, StartupPurchaseCreateView, StartupPurchaseView, StartupPurchaseCheckoutView):
            self.assertTrue(any(issubclass(item, view) for item in resolved), view.__name__)
        facade = resolve(PREFIX + "vibe-marketing/company-billing/").func.view_class
        self.assertTrue(issubclass(facade, CompanyBillingView))

    @override_settings(**ON)
    def test_pending_member_reads_my_startup_but_never_billing_or_purchases(self):
        _, client = self.member(CommunityMemberProfile.Status.PENDING)
        self.assertEqual(self.read(client).status_code, 200)
        paths = guarded_my_startup_paths()
        self.assertGreaterEqual(len(paths), 4)
        for path in paths:
            with self.subTest(path=path):
                response = self.call_guarded(client, path)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.data, REFUSAL)

    @override_settings(**ON)
    def test_pending_member_still_cannot_enrol_in_the_relay(self):
        _, client = self.member(CommunityMemberProfile.Status.PENDING)
        self.assertEqual(client.get(reverse("community_chat_session")).status_code, 403)

    @override_settings(**ON)
    def test_approved_members_still_reach_billing_and_purchases(self):
        _, client = self.member(CommunityMemberProfile.Status.APPROVED)
        self.assertEqual(self.read(client).status_code, 200)
        for path in guarded_my_startup_paths():
            with self.subTest(path=path):
                response = self.call_guarded(client, path)
                self.assertNotEqual(response.status_code, 403, response.data)

    @override_settings(**ON)
    def test_incomplete_rejected_and_suspended_members_are_refused(self):
        for status in (CommunityMemberProfile.Status.INCOMPLETE, CommunityMemberProfile.Status.REJECTED,
                       CommunityMemberProfile.Status.SUSPENDED):
            with self.subTest(status=status):
                _, client = self.member(status)
                response = self.read(client)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.data, REFUSAL)

    def test_flag_off_pending_member_is_refused_as_today(self):
        _, client = self.member(CommunityMemberProfile.Status.PENDING)
        response = self.read(client)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data, REFUSAL)
        for path in guarded_my_startup_paths():
            with self.subTest(path=path):
                self.assertEqual(self.call_guarded(client, path).status_code, 403)

    def test_an_approved_founder_from_before_is_unchanged_with_every_flag_on(self):
        older = make_named_legacy_org("vyavos")
        CommunityChatDevice.objects.create(user=older.owner, public_key="d" * 64, status="verified",
                                           verified_at=timezone.now())
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {credentials_for(older.owner).access_token}")
        responses = {}
        for flags in ({}, ALL_P1_FLAGS_ON):
            with override_settings(**flags):
                read = self.read(client)
                billing = client.get(PREFIX + "vibe-marketing/company-billing/",
                                     {"company_id": str(older.company.pk)})
                responses[bool(flags)] = (read.status_code, read.data, billing.status_code)
        self.assertEqual(responses[False], responses[True])
        self.assertEqual(responses[True][0], 200)
        self.assertNotEqual(responses[True][2], 403)

    def test_a_pending_owner_reads_my_startup_however_old_the_startup_is(self):
        for name, startup in (("new", make_new_journey_org()), ("from before", make_named_legacy_org("talathrive"))):
            _, client = self.member(CommunityMemberProfile.Status.PENDING, user=startup.owner)
            with self.subTest(name), override_settings(**ALL_P1_FLAGS_ON):
                self.assertEqual(self.read(client).status_code, 200)
                billing = client.get(PREFIX + "vibe-marketing/company-billing/", {"company_id": str(startup.company.pk)})
                self.assertEqual(billing.status_code, 403)
                self.assertEqual(billing.data, REFUSAL)
