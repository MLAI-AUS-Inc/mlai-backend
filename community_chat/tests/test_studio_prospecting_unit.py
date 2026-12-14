"""Studio authorization and provider contracts, without database or network."""
from datetime import date, timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db.models import Q
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from crm.studio import access, email, prospecting, services

ROOT = "/api/v1/community-chat/crm/studio"
SEARCH = ROOT + "/prospects/"
IMPORT = SEARCH + "import/"
AUTH = "community_chat.admin_views.is_mlai_admin_request"
ALLOW = "community_chat.crm.studio_views.actor_allowed"


@override_settings(
    COMMUNITY_CHAT_CRM_ENABLED=True,
    STUDIO_SALES_ENABLED=True,
    STUDIO_SALES_LEAD_MANAGER_IDS=(8,),
    STUDIO_SALES_ASSIGNED_ONLY_ENABLED=False,
    STUDIO_SALES_CRUSTDATA_ENABLED=True,
    STUDIO_SALES_CRUSTDATA_API_KEY="dummy-key",
)
class StudioProspectingTests(SimpleTestCase):
    def setUp(self):
        self.actor = SimpleNamespace(pk=7, is_authenticated=True, is_active=True)
        self.factory = APIRequestFactory()
        disabled = patch("community_chat.admin_views.MlaiAdminView.throttle_classes", ())
        disabled.start()
        self.addCleanup(disabled.stop)

    def request(self, method, path, payload=None, authenticated=True):
        factory = getattr(self.factory, method)
        request = factory(path, payload or {}, format="json") if method == "post" else factory(path)
        if authenticated:
            force_authenticate(request, user=self.actor)
        match = resolve(path.removeprefix(ROOT), urlconf="community_chat.crm.studio_urls")
        return match.func(request, **match.kwargs)

    def test_studio_staff_query_accepts_active_admins_not_committee(self):
        with patch.object(access, "get_user_model") as users:
            manager = users.return_value.objects
            access.sales_staff()
        manager.filter.assert_called_once_with(is_active=True)
        manager.filter.return_value.filter.assert_called_once_with(
            Q(is_superuser=True) | Q(points_admin_profile__is_active=True, points_admin_profile__role="admin"),
        )

    def test_anonymous_unverified_and_ineligible_accounts_cannot_search_or_import(self):
        with patch(AUTH, return_value=False), patch(ALLOW) as studio:
            self.assertIn(self.request("get", SEARCH, authenticated=False).status_code, (401, 403))
            self.assertEqual(self.request("post", SEARCH, {"query": "logistics"}).status_code, 403)
            studio.assert_not_called()
        with patch(AUTH, return_value=True), patch(ALLOW, return_value=False), \
             patch.object(prospecting, "search") as search, patch.object(prospecting, "import_selection") as save:
            self.assertEqual(self.request("post", SEARCH, {"query": "logistics"}).status_code, 403)
            self.assertEqual(self.request("post", IMPORT, {"selection": "opaque"}).status_code, 403)
            search.assert_not_called()
            save.assert_not_called()

    def test_my_followups_is_derived_from_authenticated_actor_and_includes_today(self):
        today = date(2026, 12, 14)
        with patch.object(services, "visible_deals") as visible, patch.object(services, "sales_today", return_value=today):
            services.deal_queue(self.actor, {"my_followups": True})
        query = visible.return_value.select_related.return_value
        query.exclude.assert_called_once_with(stage__in=services.CLOSED)
        query.exclude.return_value.filter.assert_called_once_with(owner_id=7, next_action_on__lte=today)

    @override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True)
    def test_deals_scoped_to_owner_but_studio_manager_can_see_queue(self):
        with patch.object(services, "require_staff"), patch.object(services.StudioDeal.objects, "all") as base:
            self.assertIs(services.visible_deals(self.actor), base.return_value.filter.return_value)
            base.return_value.filter.assert_called_once_with(owner_id=7)
            manager = SimpleNamespace(pk=8, is_authenticated=True)
            self.assertIs(services.visible_deals(manager), base.return_value)

    @override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True)
    def test_assignee_cannot_open_shared_accounts_contacts_or_company_search(self):
        with patch(AUTH, return_value=True), patch(ALLOW, return_value=True):
            for path in (ROOT + "/accounts/", ROOT + "/contacts/", ROOT + "/owners/", SEARCH):
                with self.subTest(path=path):
                    self.assertEqual(self.request("get", path).status_code, 403)
            status = self.request("get", ROOT + "/capabilities/")
        self.assertEqual(status.data, {"shared_workspace": False, "can_assign": False})

    @override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True)
    def test_other_owner_deal_direct_read_note_and_email_are_not_found(self):
        from crm.studio.models import StudioDeal

        deal = ROOT + "/deals/8a244633-5243-433a-b0e8-c267e299f580/"
        empty = StudioDeal.objects.none()
        with patch(AUTH, return_value=True), patch(ALLOW, return_value=True), \
             patch.object(services, "require_staff"), \
             patch.object(StudioDeal.objects, "all", return_value=empty), \
             patch("community_chat.crm.studio_views.email.queue") as queue:
            for method, path in (("get", deal), ("post", deal + "notes/"), ("post", deal + "email/send/")):
                with self.subTest(path=path):
                    self.assertEqual(self.request(method, path).status_code, 404)
            queue.assert_not_called()

    def test_rollout_is_shared_but_only_manager_can_assign(self):
        with patch(AUTH, return_value=True), patch(ALLOW, return_value=True):
            status = self.request("get", ROOT + "/capabilities/")
        self.assertEqual(status.data, {"shared_workspace": True, "can_assign": False})
        with patch.object(services, "lock_deal", return_value=SimpleNamespace(owner_id=7)) as lock:
            with self.assertRaisesRegex(services.SalesError, "studio_manager_required"):
                services.edit_deal.__wrapped__(self.actor, "example", 1, {"owner_id": 8})
            lock.assert_called_once_with(self.actor, "example", 1)

    def test_settings_gate_and_no_cache(self):
        with patch(AUTH, return_value=True), patch(ALLOW, return_value=True), \
             override_settings(STUDIO_SALES_CRUSTDATA_ENABLED=False):
            response = self.request("get", SEARCH)
        self.assertEqual(response.data, {"enabled": False})
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_search_provides_only_company_data_and_signed_selection(self):
        payload = {"companies": [
            {"basic_info": {"name": "Example Logistics", "primary_domain": "WWW.example.org", "email": "ignore@example.org"},
             "taxonomy": {"professional_network_industry": "Logistics"}},
            {"basic_info": {"name": "Duplicate", "primary_domain": "example.org"}},
            {"basic_info": {"name": "Missing domain"}},
        ]}
        response = Mock(status_code=200)
        response.iter_content.return_value = [json.dumps(payload).encode()]
        with patch(AUTH, return_value=True), patch(ALLOW, return_value=True), \
             patch.object(prospecting.services, "require_shared_access"), \
             patch.object(prospecting.requests, "post") as post:
            post.return_value.__enter__.return_value = response
            result = self.request("post", SEARCH, {"query": " Australian logistics "})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result["Cache-Control"], "no-store")
        company, = result.data["results"]
        token = company.pop("selection")
        self.assertEqual(company, {"name": "Example Logistics", "domain": "example.org", "industry": "Logistics"})
        self.assertEqual(post.call_args.args, (prospecting.SEARCH_URL,))
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(post.call_args.kwargs["json"]["search"]["query"], "Australian logistics")
        with patch.object(prospecting.services, "require_shared_access"), \
             patch.object(prospecting, "connection") as db:
            another_admin = SimpleNamespace(pk=8)
            with self.assertRaisesRegex(services.SalesError, "prospecting_selection_expired"):
                prospecting.import_selection.__wrapped__(another_admin, token)
            db.cursor.assert_not_called()
            for existing in ([], [SimpleNamespace(id="existing")]):
                with patch.object(prospecting.StudioAccount.objects, "filter") as accounts, \
                     patch.object(prospecting.services, "write_account") as create:
                    accounts.return_value.__getitem__.return_value = existing
                    account, created = prospecting.import_selection.__wrapped__(self.actor, token)
                    self.assertEqual(created, not existing)
                    if existing:
                        self.assertIs(account, existing[0])
                        create.assert_not_called()
                    else:
                        self.assertIs(account, create.return_value)
                        self.assertEqual(create.call_args.args[1]["domain"], "example.org")

    def test_import_returns_existing_account_without_overwrite(self):
        account = SimpleNamespace(pk="existing", name="Existing", domain="example.org", kind="business", lifecycle="client")
        with patch(AUTH, return_value=True), patch(ALLOW, return_value=True), \
             patch.object(prospecting, "import_selection", return_value=(account, False)) as save:
            response = self.request("post", IMPORT, {"selection": "opaque"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["account"]["lifecycle"], "client")
        self.assertFalse(response.data["created"])
        save.assert_called_once_with(self.actor, "opaque")

    @override_settings(STUDIO_SALES_EMAIL_TRANSPORT="synthetic.transport")
    def test_outbox_rechecks_actor_scope_after_cutover_or_reassignment(self):
        now = timezone.now()
        sender = "studio@example.org"
        recipient = "lead@example.net"
        contact = SimpleNamespace(email=recipient)
        for initial_scope, initial_owner, final_owner, expected in (
            (False, 9, 9, "cancelled"),  # Shared access ends while mail is queued.
            (True, 7, 9, "cancelled"),   # Assigned deal changes owners before dispatch.
            (True, 7, 7, "sent"),        # Still eligible; a control for the transport.
        ):
            with self.subTest(initial_scope=initial_scope, initial_owner=initial_owner, final_owner=final_owner):
                deal = Mock(pk="synthetic-deal", owner_id=initial_owner)
                deal.contacts.filter.return_value.first.return_value = contact
                deal.contact_roles.filter.return_value.exists.return_value = True
                with patch.object(services, "actor_allowed", return_value=True), \
                     patch.object(email, "configuration", return_value=(sender, sender)), \
                     patch.object(email, "_eligible", return_value=True), \
                     patch.object(email, "lock_deal", return_value=deal), \
                     patch.object(email.StudioSalesEmail, "objects") as outbox, \
                     patch.object(email.StudioDeal.objects, "select_for_update") as locked_deals, \
                     patch.object(email, "import_string") as import_transport:
                    outbox.filter.return_value.first.return_value = None

                    def build_queued(*, request_key, defaults):
                        self.assertEqual(request_key, "synthetic-request")
                        return SimpleNamespace(
                            pk="synthetic-mail", created_at=now, attempts=0, status="queued",
                            actor=self.actor, deal_id=deal.pk, contact=contact, save=Mock(),
                            **{k: v for k, v in defaults.items() if k != "actor"},
                        ), True

                    outbox.get_or_create.side_effect = build_queued
                    with override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=initial_scope):
                        queued = email.queue.__wrapped__(
                            self.actor, deal, contact_id=1, subject="Synthetic follow-up", body="Test only",
                            request_key="synthetic-request", confirmed_recipient=recipient,
                            confirmed_sender=sender,
                        )
                    self.assertEqual(queued.status, "queued")

                    deal.owner_id = final_owner
                    locked_deals.return_value.get.return_value = deal
                    due = outbox.select_for_update.return_value.filter.return_value.order_by.return_value
                    due.first.return_value = queued
                    with override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True):
                        self.assertTrue(email._dispatch_one.__wrapped__(now + timedelta(minutes=1)))

                    self.assertEqual(queued.status, expected)
                    self.assertIsNone(queued.next_attempt_at)
                    queued.save.assert_called_once()
                    if expected == "cancelled":
                        self.assertEqual(queued.failure_code, "eligibility_changed")
                        import_transport.assert_not_called()
                    else:
                        import_transport.assert_called_once_with("synthetic.transport")
                        import_transport.return_value.assert_called_once()
