"""Purchase route authentication/ownership contracts without DB or checkout calls."""

from types import SimpleNamespace
from unittest.mock import Mock, patch
import uuid

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory

from community_chat.account_cookies import ACCESS_COOKIE
from community_chat.account_sessions import ACCESS_TOKEN_PREFIX, InvalidAccountSession
from roo.models import PointsPurchase
from roo.views import CurrentUserPurchaseView, PointsPurchaseViewSet


@override_settings(COMMUNITY_CHAT_ALLOWED_ORIGINS=["https://example.test"])
class PurchaseAuthenticationTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.user = SimpleNamespace(pk=7, is_active=True, is_authenticated=True)
        self.session = SimpleNamespace(user=self.user, public_key="a" * 64,
                                       installation_id=uuid.uuid4(), client_id="synthetic",
                                       origin="https://example.test", platform="web", name="Synthetic")
        self.purchase = SimpleNamespace(user_id=7)
        self.key = str(uuid.uuid4())
        self.identity = patch("community_chat.authentication.authenticate_access_token", return_value=self.session).start()
        self.addCleanup(patch.stopall)
        # Keep real admission/deletion predicates in the route under test. Only
        # their persistence boundaries are mocked for this database-free suite.
        self.deletions = patch("community_chat.deletion_tasks.AccountDeletionRequest.objects").start()
        self.deletions.filter.return_value.exclude.return_value.exists.return_value = False
        self.profiles = patch("community_chat.onboarding.CommunityMemberProfile.objects").start()
        self.profiles.filter.return_value.first.return_value = SimpleNamespace(status="approved")
        self.lookup = patch("roo.views.PointsPurchase.objects.get", side_effect=self.find_purchase).start()
        self.checkout = patch("roo.views.PointsPurchaseService.create_checkout_session", return_value={
            "purchase": self.purchase, "checkout_session_id": "synthetic", "checkout_session_url": "https://example.test/checkout",
        }).start()
        self.create = patch("roo.views.PointsPurchaseService.create_purchase_for_user", return_value=self.purchase).start()
        patch("roo.views.PointsPurchaseViewSet._response_data", return_value={"id": "synthetic"}).start()

    def find_purchase(self, **lookup):
        if "user" in lookup and lookup["user"].pk != self.purchase.user_id:
            raise PointsPurchase.DoesNotExist
        return self.purchase

    def invoke(self, action, *, cookie=None, bearer=None, legacy_cookie=None):
        headers = {"HTTP_ORIGIN": "https://example.test"}
        if bearer is not None:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {bearer}"
        method = "get" if action == "retrieve" else "post"
        request = getattr(self.factory, method)("/synthetic", {}, format="json", **headers)
        if cookie is not None:
            request.COOKIES[ACCESS_COOKIE] = cookie
        if legacy_cookie is not None:
            request.COOKIES["access_token"] = legacy_cookie
        if action == "create":
            request = self.factory.post("/synthetic", {"pack_id": "synthetic"}, format="json", **headers)
            if cookie is not None:
                request.COOKIES[ACCESS_COOKIE] = cookie
            return CurrentUserPurchaseView.as_view()(request)
        return PointsPurchaseViewSet.as_view({method: action})(request, pk=self.key)

    def test_pending_rejected_suspended_and_incomplete_chat_cookies_cannot_read_checkout_or_create(self):
        for status in ("pending_review", "rejected", "suspended", "incomplete"):
            self.profiles.filter.return_value.first.return_value = SimpleNamespace(status=status)
            for action in ("retrieve", "checkout", "create"):
                with self.subTest(status=status, action=action):
                    self.assertEqual(self.invoke(action, cookie=ACCESS_TOKEN_PREFIX + "synthetic").status_code, 403)
        self.lookup.assert_not_called()
        self.checkout.assert_not_called()
        self.create.assert_not_called()

    def test_pending_deletion_blocks_even_approved_chat_purchase_routes_before_side_effects(self):
        self.deletions.filter.return_value.exclude.return_value.exists.return_value = True
        for credential in ({"cookie": ACCESS_TOKEN_PREFIX + "synthetic"},
                           {"bearer": ACCESS_TOKEN_PREFIX + "synthetic"}):
            for action in ("retrieve", "checkout", "create"):
                with self.subTest(credential=next(iter(credential)), action=action):
                    response = self.invoke(action, **credential)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.data["error"], "account_deletion_pending")
        self.deletions.filter.assert_called_with(user_id=self.user.pk)
        self.deletions.filter.return_value.exclude.assert_called_with(status="completed")
        self.profiles.filter.assert_not_called()
        self.lookup.assert_not_called()
        self.checkout.assert_not_called()
        self.create.assert_not_called()

    def test_pending_founder_exception_never_applies_to_chat_bearer_billing(self):
        self.profiles.filter.return_value.first.return_value = SimpleNamespace(status="pending_review")
        with override_settings(MY_STARTUP_PENDING_MEMBER_ACCESS_ENABLED=True):
            for action in ("retrieve", "checkout", "create"):
                self.assertEqual(self.invoke(action, bearer=ACCESS_TOKEN_PREFIX + "synthetic").status_code, 403)
        self.checkout.assert_not_called()
        self.create.assert_not_called()

    def test_approved_chat_cookie_and_bearer_are_owner_scoped(self):
        for cookie, bearer in ((ACCESS_TOKEN_PREFIX + "synthetic", None), (None, ACCESS_TOKEN_PREFIX + "synthetic")):
            for action in ("retrieve", "checkout"):
                self.assertEqual(self.invoke(action, cookie=cookie, bearer=bearer).status_code, 200)
                self.lookup.assert_called_with(pk=self.key, user=self.user)
        self.purchase.user_id = 99
        self.checkout.reset_mock()
        for action in ("retrieve", "checkout"):
            self.assertEqual(self.invoke(action, cookie=ACCESS_TOKEN_PREFIX + "synthetic").status_code, 404)
            self.lookup.assert_called_with(pk=self.key, user=self.user)
        self.checkout.assert_not_called()

    def test_present_empty_or_expired_chat_cookie_never_falls_through_to_anonymous(self):
        for action in ("retrieve", "checkout"):
            self.assertEqual(self.invoke(action, cookie="").status_code, 401)
        for action in ("retrieve", "checkout"):
            self.assertEqual(self.invoke(action, cookie="", legacy_cookie="synthetic-legacy-cookie").status_code, 401)
        self.identity.side_effect = InvalidAccountSession("synthetic")
        for action in ("retrieve", "checkout"):
            self.assertEqual(self.invoke(action, cookie="expired").status_code, 401)
        self.lookup.assert_not_called()
        self.checkout.assert_not_called()

    def test_explicit_legacy_jwt_takes_precedence_over_present_chat_cookie(self):
        self.profiles.filter.return_value.first.return_value = SimpleNamespace(status="pending_review")
        legacy_user = SimpleNamespace(pk=99, is_active=True, is_authenticated=True)
        with patch("core.authentication.CustomJWTAuthentication.authenticate", return_value=(legacy_user, {})):
            for action in ("retrieve", "checkout", "create"):
                self.assertEqual(self.invoke(action, cookie="expired", bearer="legacy-jwt").status_code,
                                 201 if action == "create" else 200)
        self.identity.assert_not_called()
        self.profiles.filter.assert_not_called()
        self.lookup.assert_called_with(pk=self.key)
        self.create.assert_called_once()
        self.assertIs(self.create.call_args.kwargs["user"], legacy_user)

    def test_anonymous_uuid_and_legacy_cookie_purchase_links_retain_existing_policy(self):
        for action in ("retrieve", "checkout"):
            self.assertEqual(self.invoke(action).status_code, 200)
            self.lookup.assert_called_with(pk=self.key)
        legacy_user = SimpleNamespace(pk=99, is_active=True, is_authenticated=True)
        with patch("core.authentication.CustomJWTAuthentication.authenticate", return_value=(legacy_user, {})):
            for action in ("retrieve", "checkout"):
                self.assertEqual(self.invoke(action, legacy_cookie="synthetic-legacy-cookie").status_code, 200)
                self.lookup.assert_called_with(pk=self.key)
        self.identity.assert_not_called()

    def test_service_creation_keeps_its_existing_authenticator_selection(self):
        view = PointsPurchaseViewSet()
        view.action_map = {"post": "create"}
        view.request = self.factory.post("/synthetic", {})
        view.request.COOKIES[ACCESS_COOKIE] = "present"
        self.assertEqual([type(item).__name__ for item in view.get_authenticators()], ["CustomJWTAuthentication"])
