"""MLAI Chat's Admin gate without a database: the route audit, ``admin/access/``,
the service guards and the overview's summaries and rates."""

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.db import transaction
from django.db.models import Q, QuerySet
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from django.utils import timezone as django_timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat.admin_access import AdminError, require_mlai_admin
from community_chat.admin_views import AdminAccessView, MlaiAdminView
from community_chat.crm import serializers as wire
from community_chat.crm import services, urls as crm_urls, views
from community_chat.throttles import CommunityChatScopedThrottle
from core.models import User
from crm import blasts, contact_import
from crm.models import Blast, CrmAuditEvent, Segment
from crm.queries import delivery_rate
from crm.studio import access as studio_access, email as studio_email, prospecting
from crm.studio import services as studio_services
from roo.permissions import is_mlai_admin_user, mlai_admin_role

from .api_fixtures import crm_view_routes

NOW = datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc)
ADMIN_ACCESS_PATH = "/api/v1/community-chat/admin/access/"
# The only Admin views a non-admin may reach; both reveal nothing to them.
OPEN_VIEWS = {views.AccessView, AdminAccessView}


def admin_gate(is_admin=True, *, verified=True):
    return (
        patch("community_chat.admin_access.has_verified_installation", return_value=verified),
        patch("community_chat.admin_access.is_mlai_admin_user", return_value=is_admin),
    )


def signed_in(path=ADMIN_ACCESS_PATH, *, installation=True, **user_fields):
    request = APIRequestFactory().get(path)
    user = User(email="someone@example.test", is_active=True, **user_fields)
    force_authenticate(request, user=user)
    if installation:
        request.community_chat_public_key = "a" * 64
        request.community_chat_installation_id = uuid.uuid4()
    return request


class RouteAuditTests(SimpleTestCase):
    """A CRM endpoint added without the MLAI admin gate fails here."""

    def test_every_crm_route_subclasses_the_admin_view_and_is_admin_only(self):
        seen = set()
        for path, view in crm_view_routes(crm_urls.urlpatterns):
            with self.subTest(route=path):
                self.assertIsNotNone(view, "CRM routes must be class-based MlaiAdminView views")
                self.assertTrue(issubclass(view, MlaiAdminView), view)
                seen.add(view)
                if view not in OPEN_VIEWS:
                    self.assertIs(view.admin_only, True, view)
        self.assertIn(views.AccessView, seen)
        self.assertGreater(len(seen), 20)

    def test_nested_studio_routes_keep_their_prefix_and_parameters(self):
        routes = dict(crm_view_routes(crm_urls.urlpatterns))
        path = "studio/deals/<uuid:deal_id>/email/send/"
        self.assertIn(path, routes)
        url = f"/api/v1/community-chat/crm/studio/deals/{uuid.uuid4()}/email/send/"
        self.assertIs(resolve(url).func.view_class, routes[path])

    def test_database_route_audit_includes_and_resolves_every_studio_leaf(self):
        from .test_admin_gate_database import crm_routes
        from community_chat.crm import studio_urls

        routes = list(crm_routes())
        studio = [(path, view) for path, view in routes if path.startswith("studio/")]
        self.assertEqual(len(studio), len(studio_urls.urlpatterns))
        self.assertGreater(len(studio), 0)
        self.assertEqual(
            {view for _, view in studio},
            {pattern.callback.view_class for pattern in studio_urls.urlpatterns},
        )
        for path, view in routes:
            with self.subTest(path=path):
                self.assertNotIn("<", path)
                self.assertIs(resolve("/api/v1/community-chat/crm/" + path).func.view_class, view)

    def test_admin_access_is_mounted_beside_the_crm_routes(self):
        view = resolve(ADMIN_ACCESS_PATH).func.view_class
        self.assertIs(view, AdminAccessView)
        self.assertTrue(issubclass(view, MlaiAdminView))
        self.assertIs(view.admin_only, False)
        self.assertEqual(view.community_chat_throttle_scope, "community_chat_admin")

    def test_only_the_access_views_open_the_gate(self):
        for view in OPEN_VIEWS:
            with self.subTest(view=view.__name__):
                self.assertIs(view.admin_only, False)
        self.assertIs(MlaiAdminView.admin_only, True)
        self.assertIs(views.CrmView.admin_only, True)


class Probe(MlaiAdminView):
    def get(self, request):
        return Response({"ok": True})


@patch.object(CommunityChatScopedThrottle, "allow_request", return_value=True)
class AdminGateTests(SimpleTestCase):
    def call(self, view, request):
        response = view.as_view()(request)
        response.render()
        return response

    def test_admins_pass_and_everyone_else_gets_403(self, _throttle):
        for is_admin, verified, status in ((True, True, 200), (False, True, 403), (True, False, 403)):
            device, role = admin_gate(is_admin, verified=verified)
            with self.subTest(is_admin=is_admin, verified=verified), device, role:
                response = self.call(Probe, signed_in())
                self.assertEqual(response.status_code, status)
                self.assertEqual(response["Cache-Control"], "no-store")
                if status == 403:
                    self.assertEqual(response.data, {"error": "not_authorised", "outcome": "not_authorised"})

    def test_a_jwt_session_is_refused_even_for_a_superuser(self, _throttle):
        with patch("community_chat.admin_access.is_mlai_admin_user") as role:
            response = self.call(Probe, signed_in(installation=False, is_superuser=True))
        self.assertEqual(response.status_code, 403)
        role.assert_not_called()

    @override_settings(COMMUNITY_CHAT_CRM_ENABLED=True)
    def test_admin_access_lists_sections_for_admins_only(self, _throttle):
        device, role = admin_gate()
        with device, role, patch("community_chat.admin_access.mlai_admin_role", return_value="committee"), patch(
            "community_chat.admin_views.mlai_admin_role", return_value="committee",
        ):
            response = self.call(AdminAccessView, signed_in())
        self.assertEqual((response.status_code, response.data), (200, {
            "is_admin": True, "sections": ["crm", "shop", "team"], "can_access_projects": False,
        }))
        self.assertEqual(response["Cache-Control"], "no-store")

        device, role = admin_gate(False)
        with device, role:
            response = self.call(AdminAccessView, signed_in())
        self.assertEqual((response.status_code, response.data), (200, {"is_admin": False, "sections": []}))

        response = self.call(AdminAccessView, signed_in(installation=False, is_superuser=True))
        self.assertEqual(response.data, {"is_admin": False, "sections": []})

    @override_settings(SHOP_ADMIN_ENABLED=False)
    def test_shop_can_be_hidden_without_revoking_admin_access(self, _throttle):
        device, role = admin_gate()
        with device, role, patch("community_chat.admin_access.mlai_admin_role", return_value="committee"), patch(
            "community_chat.admin_views.mlai_admin_role", return_value="committee",
        ):
            response = self.call(AdminAccessView, signed_in())
        self.assertTrue(response.data["is_admin"])
        self.assertIn("team", response.data["sections"])
        self.assertNotIn("shop", response.data["sections"])

    @override_settings(COMMUNITY_CHAT_CRM_ENABLED=False)
    def test_admin_access_keeps_member_progress_while_crm_is_off(self, _throttle):
        device, role = admin_gate()
        with device, role, patch(
            "community_chat.admin_access.mlai_admin_role", return_value="admin",
        ), patch(
            "community_chat.admin_views.mlai_admin_role", return_value="admin",
        ), patch("community_chat.admin_access.CommitteePortfolioMembership.objects.filter") as committee:
            committee.return_value.exists.return_value = False
            response = self.call(AdminAccessView, signed_in(pk=123))
        self.assertEqual(response.data, {
            "is_admin": True, "sections": ["shop", "team", "member_progress", "monthly_update_checks"],
            "can_access_projects": True,
        })


class MlaiAdminRoleUnitTests(SimpleTestCase):
    """The paths that need no ``PointsAdmin`` lookup."""

    def test_anonymous_inactive_and_superuser(self):
        self.assertIsNone(mlai_admin_role(None))
        self.assertIsNone(mlai_admin_role(User(email="gone@example.test", is_active=False, is_superuser=True)))
        self.assertEqual(mlai_admin_role(User(email="root@example.test", is_superuser=True)), "superuser")
        self.assertTrue(is_mlai_admin_user(User(email="root@example.test", is_superuser=True)))


class ServiceGuardTests(SimpleTestCase):
    """Each write a view calls refuses a non-admin actor before any database work."""

    def entry_points(self, actor):
        some_id = uuid.uuid4()
        return {
            "create_contact": lambda: services.create_contact({"email": "a@example.test"}, actor=actor, now=NOW),
            "update_contact": lambda: services.update_contact(some_id, {"city": "Melbourne"}, actor=actor, now=NOW),
            "stop_messaging": lambda: services.stop_messaging(
                some_id, ["email"], reason="", actor=actor, now=NOW
            ),
            "save_segment": lambda: services.save_segment(
                None, {"name": "Founders", "definition": {"rules": []}}, actor=actor, now=NOW
            ),
            "delete_segment": lambda: services.delete_segment(Segment(name="Founders"), actor=actor),
            "save_blast_draft": lambda: services.save_blast_draft(
                None, {"purpose": "marketing"}, actor=actor, now=NOW
            ),
            "start_upload_import": lambda: contact_import.start_upload_import(
                file_name="people.csv", consent="none", column_plan={"Email": "email"}, actor=actor
            ),
            "apply_upload_chunk": lambda: contact_import.apply_upload_chunk(
                some_id, start_row=0, rows=[{"Email": "a@example.test"}], actor=actor
            ),
            "finish_upload_import": lambda: contact_import.finish_upload_import(some_id, actor=actor),
            "cancel_upload_import": lambda: contact_import.cancel_upload_import(some_id, actor=actor),
            "queue_blast": lambda: blasts.queue_blast(
                some_id, confirm={"email": 1}, idempotency_key="key-1", actor=actor
            ),
            "cancel_blast": lambda: blasts.cancel_blast(some_id, actor=actor),
            "send_tests": lambda: blasts.send_tests(some_id, ["email"], user=actor),
        }

    def test_non_admin_actors_are_refused(self):
        actor = User(email="member@example.test", is_active=True)
        with patch("community_chat.admin_access.is_mlai_admin_user", return_value=False) as role:
            for name, call in self.entry_points(actor).items():
                with self.subTest(entry_point=name), self.assertRaises(AdminError) as caught:
                    call()
                self.assertEqual((caught.exception.code, caught.exception.status), ("not_authorised", 403))
        self.assertTrue(all(args == ((actor,), {}) for args in role.call_args_list))
        self.assertEqual(role.call_count, len(self.entry_points(actor)))

    def test_a_missing_actor_is_refused(self):
        for name, call in self.entry_points(None).items():
            with self.subTest(entry_point=name), self.assertRaises(AdminError):
                call()

    def test_the_guard_itself(self):
        with self.assertRaises(AdminError):
            require_mlai_admin(None)
        require_mlai_admin(User(email="root@example.test", is_superuser=True))


class OverviewRateTests(SimpleTestCase):
    def test_delivery_rate(self):
        self.assertIsNone(delivery_rate(0, 0))
        self.assertIsNone(delivery_rate(0, 3))
        self.assertEqual(delivery_rate(12842, 90), 0.993)
        self.assertEqual(delivery_rate(4, 0), 1.0)
        self.assertEqual(delivery_rate(3, 1), 0.6667)
        self.assertEqual(delivery_rate(2, 5), 0.0)


def audit_row(action, target_type="", target_id="", detail=None, actor=None):
    return CrmAuditEvent(
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail if detail is not None else {},
        actor=actor,
        created_at=NOW,
    )


class ActivitySummaryTests(SimpleTestCase):
    def setUp(self):
        self.blast = Blast(subject="October update")
        self.blasts = {str(self.blast.pk): self.blast}

    def summary(self, *args, **kwargs):
        return wire.activity_summary(audit_row(*args, **kwargs), self.blasts)

    def test_imports(self):
        upload = {"operation": "finish", "dry_run": False, "counts": {"created": 20, "updated": 4, "unchanged": 9}}
        self.assertEqual(self.summary("import", "contact_import", detail=upload), "24 contacts imported")
        self.assertEqual(
            self.summary("import", "contact_import", detail={"created": 1, "rows": 3}), "1 contact imported"
        )
        dry_run = {**upload, "dry_run": True}
        self.assertEqual(self.summary("import", "contact_import", detail=dry_run), "Import checked: 24 contacts")
        self.assertEqual(self.summary("import", "contact_import", detail={"operation": "cancel"}), "Import stopped")
        self.assertEqual(
            self.summary("import", "contact_import", detail={"counts": {"created": "lots", "updated": True}}),
            "0 contacts imported",
        )

    def test_campaigns_are_named_from_the_blast(self):
        blast_id = str(self.blast.pk)
        cases = {
            ("send", "queue"): 'Campaign "October update" sent',
            ("send", "cancel"): 'Campaign "October update" cancelled',
            ("send", "test"): 'Test of campaign "October update" sent',
            ("send", "refuse"): 'Campaign "October update" stopped: its creator is no longer an admin',
            ("edit", "create"): 'Campaign "October update" drafted',
        }
        for (action, operation), expected in cases.items():
            with self.subTest(operation=operation):
                self.assertEqual(self.summary(action, "blast", blast_id, {"operation": operation}), expected)
        self.assertEqual(self.summary("send", "blast", str(uuid.uuid4()), {"operation": "queue"}), "Campaign sent")

    def test_long_titles_are_shortened(self):
        self.blast.subject = "A very long subject line " * 5
        line = self.summary("send", "blast", str(self.blast.pk), {"operation": "queue"})
        self.assertLess(len(line), 90)
        self.assertIn("…", line)

    def test_everything_else(self):
        self.assertEqual(self.summary("sync", "luma_calendar", detail={"events_synced": 3}), "Luma sync")
        self.assertEqual(self.summary("sync", "listmonk"), "Email feedback synced")
        self.assertEqual(self.summary("sync", "somewhere_new"), "Sync")
        self.assertEqual(self.summary("edit", "contact", detail={"operation": "create"}), "Contact added")
        self.assertEqual(self.summary("edit", "contact", detail={"operation": "update"}), "Contact edited")
        self.assertEqual(self.summary("edit", "segment", detail={"operation": "delete"}), "Segment deleted")
        self.assertEqual(self.summary("opt_out", "contact", detail={"channels": ["sms"]}), "Contact opted out")
        self.assertEqual(self.summary("export"), "Export")

    def test_detail_text_never_reaches_the_line(self):
        detail = {"operation": "queue", "reason": "ada@example.com asked", "fields": ["email"]}
        for action, target in (("send", "blast"), ("edit", "contact"), ("opt_out", "contact"), ("import", "")):
            with self.subTest(action=action):
                self.assertNotIn("ada@", self.summary(action, target, str(self.blast.pk), detail))

    def test_rows_are_whitelisted(self):
        actor = User(pk=7, email="sam@example.test", first_name="Sam", last_name="Donegan")
        row = wire.activity_row(
            audit_row("opt_out", "contact", detail={"channels": ["email"], "reason": "secret"}, actor=actor),
            self.blasts,
        )
        self.assertEqual(
            row,
            {
                "action": "opt_out",
                "created_at": "2026-10-25T01:00:00Z",
                "actor_name": "Sam Donegan",
                "summary": "Contact opted out",
            },
        )
        self.assertIsNone(wire.activity_row(audit_row("sync", "luma_calendar"), {})["actor_name"])


STUDIO_ROOT = "/api/v1/community-chat/crm/studio"
STUDIO_SEARCH = STUDIO_ROOT + "/prospects/"
STUDIO_IMPORT = STUDIO_SEARCH + "import/"
STUDIO_AUTH = "community_chat.admin_views.is_mlai_admin_request"
STUDIO_ALLOW = "community_chat.crm.studio_views.actor_allowed"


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
        match = resolve(path.removeprefix(STUDIO_ROOT), urlconf="community_chat.crm.studio_urls")
        return match.func(request, **match.kwargs)

    def test_studio_staff_query_accepts_active_admins_not_committee(self):
        with patch.object(studio_access, "get_user_model") as users:
            manager = users.return_value.objects
            studio_access.sales_staff()
        manager.filter.assert_called_once_with(is_active=True)
        manager.filter.return_value.filter.assert_called_once_with(
            Q(is_superuser=True) | Q(points_admin_profile__is_active=True, points_admin_profile__role="admin"),
        )

    def test_anonymous_unverified_and_ineligible_accounts_cannot_search_or_import(self):
        with patch(STUDIO_AUTH, return_value=False), patch(STUDIO_ALLOW) as studio:
            self.assertIn(self.request("get", STUDIO_SEARCH, authenticated=False).status_code, (401, 403))
            self.assertEqual(self.request("post", STUDIO_SEARCH, {"query": "logistics"}).status_code, 403)
            studio.assert_not_called()
        with patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=False), \
             patch.object(prospecting, "search") as search, patch.object(prospecting, "import_selection") as save:
            self.assertEqual(self.request("post", STUDIO_SEARCH, {"query": "logistics"}).status_code, 403)
            self.assertEqual(self.request("post", STUDIO_IMPORT, {"selection": "opaque"}).status_code, 403)
            search.assert_not_called()
            save.assert_not_called()

    def test_my_followups_is_derived_from_authenticated_actor_and_includes_today(self):
        today = date(2026, 12, 14)
        with patch.object(studio_services, "visible_deals") as visible, patch.object(studio_services, "sales_today", return_value=today):
            studio_services.deal_queue(self.actor, {"my_followups": True})
        query = visible.return_value.select_related.return_value
        query.exclude.assert_called_once_with(stage__in=studio_services.CLOSED)
        query.exclude.return_value.filter.assert_called_once_with(owner_id=7, next_action_on__lte=today)

    @override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True)
    def test_deals_scoped_to_owner_but_studio_manager_can_see_queue(self):
        with patch.object(studio_services, "require_staff"), patch.object(studio_services.StudioDeal.objects, "all") as base:
            self.assertIs(studio_services.visible_deals(self.actor), base.return_value.filter.return_value)
            base.return_value.filter.assert_called_once_with(owner_id=7)
            manager = SimpleNamespace(pk=8, is_authenticated=True)
            self.assertIs(studio_services.visible_deals(manager), base.return_value)

    @override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True)
    def test_assignee_cannot_open_shared_accounts_contacts_or_company_search(self):
        with patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=True):
            for path in (STUDIO_ROOT + "/accounts/", STUDIO_ROOT + "/contacts/", STUDIO_ROOT + "/owners/", STUDIO_SEARCH):
                with self.subTest(path=path):
                    self.assertEqual(self.request("get", path).status_code, 403)
            status = self.request("get", STUDIO_ROOT + "/capabilities/")
        self.assertEqual(status.data, {"shared_workspace": False, "can_assign": False})

    @override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True)
    def test_other_owner_deal_direct_read_note_and_email_are_not_found(self):
        from crm.studio.models import StudioDeal

        deal = STUDIO_ROOT + "/deals/8a244633-5243-433a-b0e8-c267e299f580/"
        base, scoped = Mock(spec=QuerySet), Mock(spec=QuerySet)
        base.filter.return_value = scoped
        scoped.model = StudioDeal
        scoped.get.side_effect = StudioDeal.DoesNotExist
        scoped.select_for_update.return_value = scoped
        with patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=True), \
             patch.object(transaction.Atomic, "__enter__"), patch.object(transaction.Atomic, "__exit__", return_value=False), \
             patch.object(studio_services, "require_staff"), \
             patch.object(StudioDeal.objects, "all", return_value=base), \
             patch("community_chat.crm.studio_views.email.queue") as queue:
            for method, path in (("get", deal), ("post", deal + "notes/"), ("post", deal + "email/send/")):
                with self.subTest(path=path):
                    response = self.request(method, path)
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response["Cache-Control"], "private, no-store")
            queue.assert_not_called()
            base.filter.assert_called_with(owner_id=self.actor.pk)
            base.get.assert_not_called()

    def test_rollout_is_shared_but_only_manager_can_assign(self):
        with patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=True):
            status = self.request("get", STUDIO_ROOT + "/capabilities/")
        self.assertEqual(status.data, {"shared_workspace": True, "can_assign": False})
        with patch.object(studio_services, "lock_deal", return_value=SimpleNamespace(owner_id=7)) as lock:
            with self.assertRaisesRegex(studio_services.SalesError, "studio_manager_required"):
                studio_services.edit_deal.__wrapped__(self.actor, "example", 1, {"owner_id": 8})
            lock.assert_called_once_with(self.actor, "example", 1)

    def test_settings_gate_and_no_cache(self):
        with patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=True), \
             override_settings(STUDIO_SALES_CRUSTDATA_ENABLED=False):
            response = self.request("get", STUDIO_SEARCH)
        self.assertEqual(response.data, {"enabled": False})
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_search_provides_only_company_data_and_signed_selection(self):
        payload = {"companies": [
            {"basic_info": {"name": "Example Logistics", "primary_domain": "WWW.example.org", "email": "ignore@example.org"},
             "taxonomy": {"professional_network_industry": "Logistics"}},
            {"basic_info": {"name": "Duplicate", "primary_domain": "example.org"}},
            {"basic_info": {"name": "Missing domain"}},
        ]}
        response = Mock(status_code=200)
        response.iter_content.return_value = [json.dumps(payload).encode()]
        with patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=True), \
             patch.object(prospecting.services, "require_shared_access"), \
             patch.object(prospecting.requests, "post") as post:
            post.return_value.__enter__.return_value = response
            result = self.request("post", STUDIO_SEARCH, {"query": " Australian logistics "})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result["Cache-Control"], "private, no-store")
        company, = result.data["results"]
        token = company.pop("selection")
        self.assertEqual(company, {"name": "Example Logistics", "domain": "example.org", "industry": "Logistics"})
        self.assertEqual(post.call_args.args, (prospecting.SEARCH_URL,))
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(post.call_args.kwargs["json"]["search"]["query"], "Australian logistics")
        with patch.object(prospecting.services, "require_shared_access"), \
             patch.object(prospecting, "connection") as db:
            another_admin = SimpleNamespace(pk=8)
            with self.assertRaisesRegex(studio_services.SalesError, "prospecting_selection_expired"):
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

    def test_provider_failures_are_not_empty_success(self):
        failures = (
            (429, b"{}", 429, "prospecting_rate_limited"),
            (302, b"{}", 502, "prospecting_unavailable"),
            (200, b"not JSON", 502, "prospecting_unavailable"),
            (200, b'{"companies":null}', 502, "prospecting_unavailable"),
            (200, b"x" * (prospecting.MAX_RESPONSE_BYTES + 1), 502, "prospecting_unavailable"),
        )
        for status, body, expected_status, error in failures:
            with self.subTest(status=status, error=error), \
                 patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=True), \
                 patch.object(prospecting.services, "require_shared_access"), \
                 patch.object(prospecting.requests, "post") as post:
                response = Mock(status_code=status)
                response.iter_content.return_value = [body]
                post.return_value.__enter__.return_value = response
                result = self.request("post", STUDIO_SEARCH, {"query": "logistics"})
                self.assertEqual(result.status_code, expected_status)
                self.assertEqual(result.data, {"error": error})
                self.assertEqual(result["Cache-Control"], "private, no-store")

    def test_provider_display_fields_are_safe_to_persist(self):
        payload = {"companies": [{"basic_info": {
            "name": "Example\u0000\nLogistics\ud800", "primary_domain": "example.org",
        }}]}
        company, = prospecting._companies(payload)
        self.assertEqual(company["name"], "Example Logistics")

    def test_import_returns_existing_account_without_overwrite(self):
        account = SimpleNamespace(pk="existing", name="Existing", domain="example.org", kind="business", lifecycle="client")
        with patch(STUDIO_AUTH, return_value=True), patch(STUDIO_ALLOW, return_value=True), \
             patch.object(prospecting, "import_selection", return_value=(account, False)) as save:
            response = self.request("post", STUDIO_IMPORT, {"selection": "opaque"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["account"]["lifecycle"], "client")
        self.assertFalse(response.data["created"])
        save.assert_called_once_with(self.actor, "opaque")

    @override_settings(STUDIO_SALES_EMAIL_TRANSPORT="synthetic.transport")
    def test_outbox_rechecks_actor_scope_after_cutover_or_reassignment(self):
        now = django_timezone.now()
        sender = "studio@example.org"
        recipient = "lead@example.net"
        contact = SimpleNamespace(email=recipient)
        for initial_scope, initial_owner, final_owner, previous_attempts, expected in (
            (False, 9, 9, 0, "unknown"),  # Shared access ends while mail is queued.
            (True, 7, 9, 0, "unknown"),   # Assigned deal changes owners before dispatch.
            (True, 7, 9, 1, "unknown"),     # A previous retry may have reached the provider.
            (True, 7, 7, 1, "sent"),        # Still eligible; same idempotency key is used.
        ):
            with self.subTest(initial_scope=initial_scope, initial_owner=initial_owner, final_owner=final_owner,
                              previous_attempts=previous_attempts):
                deal = Mock(pk="synthetic-deal", owner_id=initial_owner)
                deal.contacts.filter.return_value.first.return_value = contact
                deal.contact_roles.filter.return_value.exists.return_value = True
                with patch.object(studio_services, "actor_allowed", return_value=True), \
                     patch.object(studio_email, "configuration", return_value=(sender, sender)), \
                     patch.object(studio_email, "_eligible", return_value=True), \
                     patch.object(studio_email, "lock_deal", return_value=deal), \
                     patch.object(studio_email.StudioSalesEmail, "objects") as outbox, \
                     patch.object(studio_email.StudioDeal.objects, "select_for_update") as locked_deals, \
                     patch.object(studio_email, "import_string") as import_transport:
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
                        queued = studio_email.queue.__wrapped__(
                            self.actor, deal, contact_id=1, subject="Synthetic follow-up", body="Test only",
                            request_key="synthetic-request", confirmed_recipient=recipient,
                            confirmed_sender=sender,
                        )
                    self.assertEqual(queued.status, "queued")

                    queued.attempts = previous_attempts
                    deal.owner_id = final_owner
                    locked_deals.return_value.get.return_value = deal
                    due = outbox.select_for_update.return_value.filter.return_value.order_by.return_value
                    due.first.return_value = queued
                    with override_settings(STUDIO_SALES_ASSIGNED_ONLY_ENABLED=True):
                        self.assertTrue(studio_email._dispatch_one.__wrapped__(now + timedelta(minutes=1)))

                    self.assertEqual(queued.status, expected)
                    self.assertIsNone(queued.next_attempt_at)
                    queued.save.assert_called_once()
                    if expected != "sent":
                        self.assertEqual(queued.failure_code, "eligibility_changed")
                        import_transport.assert_not_called()
                    else:
                        import_transport.assert_called_once_with("synthetic.transport")
                        import_transport.return_value.assert_called_once_with(
                            studio_email._payload(queued), idempotency_key="studio-sales-synthetic-mail",
                        )
