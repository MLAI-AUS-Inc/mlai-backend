"""PostgreSQL-backed checks that only MLAI admins reach the Admin area; runs in CI."""

import re
import uuid
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from community_chat.admin_access import AdminError
from community_chat.admin_views import AdminAccessView
from community_chat.crm import services, urls as crm_urls, views
from community_chat.models import ChatRole, CommunityChatDevice
from crm import blasts, contact_import
from crm.models import Blast, BlastDelivery, Contact, CrmAuditEvent, Segment
from roo.models import PointsAdmin

from .api_fixtures import PREFIX, CrmApiMixin, crm_enabled, crm_view_routes, make_contact

SHOP_PRODUCTS = "/api/v1/community-chat/admin/shop/products/"
ADMIN_ACCESS = "/api/v1/community-chat/admin/access/"
METHODS = ("get", "post", "put", "patch", "delete")
OPEN_VIEWS = {views.AccessView, AdminAccessView}


def crm_routes():
    """(path, view) for every CRM route, with each URL parameter filled by a fresh UUID."""

    for pattern, view in crm_view_routes(crm_urls.urlpatterns):
        assert view is not None, f"CRM route {pattern} must use a class-based view"
        path = re.sub(r"<uuid:\w+>", lambda _match: str(uuid.uuid4()), pattern).replace("<slug:key>", "news")
        unfilled = re.search(r"<[^>]+>", path)
        assert unfilled is None, f"fill the {unfilled.group()} parameter in {pattern}"
        yield path, view


@crm_enabled
@override_settings(COMMUNITY_CHAT_MEMBER_PROGRESS_LOCATION_ACCOUNT_IDS=set())
class AdminAccessMatrixDatabaseTests(CrmApiMixin, TestCase):
    """One read and one write, for every kind of account the plan names."""

    def requests(self, client):
        overview = client.get(PREFIX + "overview/")
        preview = client.post(PREFIX + "segments/preview/", {"definition": {}}, format="json")
        access = client.get(ADMIN_ACCESS)
        return overview, preview, access

    def assert_admin(self, client, *, progress=False, locations=False):
        overview, preview, access = self.requests(client)
        self.assertEqual((overview.status_code, preview.status_code), (200, 200))
        self.assertEqual(client.get(SHOP_PRODUCTS).status_code, 200)
        sections = ["crm", "shop", "team"]
        if progress:
            sections.append("member_progress")
        if locations:
            sections.append("member_progress_locations")
        if progress:
            sections.append("monthly_update_checks")
        self.assertEqual((access.status_code, access.json()), (200, {
            "is_admin": True, "sections": sections, "can_access_projects": progress,
        }))

    def assert_refused(self, client):
        overview, preview, access = self.requests(client)
        for response in (overview, preview, client.get(SHOP_PRODUCTS)):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"error": "not_authorised", "outcome": "not_authorised"})
        self.assertEqual((access.status_code, access.json()), (200, {"is_admin": False, "sections": []}))

    def test_monthly_report_keeps_private_memo_out_and_counts_credit_once(self):
        from organizations.models import Organization
        from roo.models import Ledger
        from startup_updates.models import (
            MonthlyEvidenceSnapshot, MonthlyUpdateApproval, MonthlyUpdateDraft, MonthlyUpdateRevision,
        )
        from startup_updates.rewards import MELBOURNE, STANDARD_POINTS

        path = "/api/v1/community-chat/admin/monthly-update-checks/"
        self.assertEqual(self.client.get(path).status_code, 403)
        actor = self.chat_user("pulse-founder@example.test", "h")
        admin = self.account_client(self.chat_user("pulse-admin@example.test", "i", role="admin"))
        now = timezone.now()
        month = now.astimezone(MELBOURNE).date().replace(day=1)
        org = Organization.objects.create(name="Demo", domain="pulse.example.test")
        snapshot = MonthlyEvidenceSnapshot.objects.create(organization=org, month=month, content_hash="a" * 64)
        draft = MonthlyUpdateDraft.objects.create(
            organization=org, month=month, published_at=now, first_published_at=now,
        )
        for number in (1, 2):
            revision = MonthlyUpdateRevision.objects.create(
                draft=draft, snapshot=snapshot, number=number, audience="private",
                content_hash=str(number) * 64, structured_memo={"summary": "private memo withheld"},
            )
            MonthlyUpdateApproval.objects.create(
                revision=revision, actor=actor, audience_visibility=["just_me"], content_hash=revision.content_hash,
            )
        Ledger.objects.create(
            user=actor, kind="EARN", source="STARTUP_UPDATE", delta=STANDARD_POINTS,
            reference_type="MONTHLY_UPDATE_DRAFT", reference_id=str(draft.pk),
        )
        response = admin.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"private memo withheld", response.content)
        self.assertNotIn(actor.email.encode(), response.content)
        self.assertEqual([(r["points"], r["reasons"][0]["code"]) for r in response.json()["results"]],
                         [(0, "previously_approved"), (STANDARD_POINTS, "private")])

    def test_monthly_discounts_follow_pricing_even_without_an_award(self):
        from datetime import datetime, timezone as utc
        from unittest.mock import patch

        from core.models import SlackFounderAccountLink
        from founder_tools.models import VibeRaisingCompany
        from organizations.models import Organization
        from startup_updates.benefits import has_monthly_update_discount
        from startup_updates.models import (
            MonthlyEvidenceSnapshot, MonthlyUpdateApproval, MonthlyUpdateDraft, MonthlyUpdateRevision, UserStartupBinding,
        )
        from startup_updates.rewards import MELBOURNE

        path = "/api/v1/community-chat/admin/monthly-update-checks/"
        admin = self.account_client(self.chat_user("report@example.test", "h", role="admin"))
        actor = self.chat_user("owner@example.test", "i")
        slack = self.chat_user("alias@example.test", "j")
        actor.first_name = "Example"
        actor.save(update_fields=["first_name"])
        SlackFounderAccountLink.objects.create(slack_user=slack, founder_user=actor)
        org = Organization.objects.create(name="Synthetic Studio", domain="synthetic.example.test")
        binding = UserStartupBinding.objects.create(user=actor, organization=org, role="Director")
        # Cross both Melbourne's spring DST boundary and a calendar month.
        then = datetime(2026, 9, 15, 1, tzinfo=utc.utc)
        month = then.astimezone(MELBOURNE).date().replace(day=1)
        company = VibeRaisingCompany.objects.create(
            organization=org, name=org.name, registered=True, abn="89000000019",
            entity_type_code="OIE", abr_verified_at=then,
        )
        expiry = then + timedelta(days=30)

        def check(code=None, *, now=expiry - timedelta(microseconds=1)):
            # Freeze the report and pricing clocks without moving the API session's expiry.
            from community_chat import admin_monthly_update_checks as report

            with patch.object(report, "timezone") as clock:
                clock.now.return_value = now
                response = admin.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(company.abn.encode(), response.content)
            self.assertNotIn(str(actor.community_chat_profile_id).encode(), response.content)
            rows = response.json()["discounts"]
            self.assertTrue(any(not r["startups"] for r in rows))
            matches = [r for r in rows if r["name"] == "Example"]
            self.assertEqual(len(matches), 1)
            row = matches[0]
            with patch("roo.services.timezone.now", return_value=now):
                self.assertEqual(row["status"] == "active", has_monthly_update_discount(slack))
            if code:
                self.assertEqual(row["reasons"][0]["code"], code)
            else:
                self.assertEqual(row["expires_at"], expiry.isoformat())
                self.assertEqual(row["reasons"], [])

        check("missing")
        draft = MonthlyUpdateDraft.objects.create(organization=org, month=month)
        check("pending", now=then)
        draft.published_at = draft.first_published_at = then
        draft.save()
        snapshot = MonthlyEvidenceSnapshot.objects.create(organization=org, month=month, content_hash="a" * 64)
        for number, audience in enumerate(("private", "community", "private"), 1):
            revision = MonthlyUpdateRevision.objects.create(
                draft=draft, snapshot=snapshot, number=number, audience=audience, content_hash=str(number) * 64,
                structured_memo={"summary": "We opened our pilot with local schools."},
            )
            approval = MonthlyUpdateApproval.objects.create(
                revision=revision, actor=actor, content_hash=revision.content_hash,
                audience_visibility=["just_me" if audience == "private" else audience],
            )
            MonthlyUpdateApproval.objects.filter(pk=approval.pk).update(approved_at=then + timedelta(days=number - 1))
            check("private" if number == 1 else None)
        check("expired", now=expiry)
        company.abr_verified_at = None
        company.save(update_fields=["abr_verified_at"])
        check("unverified")
        binding.coworking_discount_eligible = False
        binding.save(update_fields=["coworking_discount_eligible"])
        check("disabled")

    def test_committee_admin_and_superusers_get_in(self):
        self.assert_admin(self.client)
        admin = self.chat_user("role-admin@example.test", "c", role="admin")
        admin_client = self.account_client(admin)
        self.assert_admin(admin_client, progress=True)
        with override_settings(COMMUNITY_CHAT_MEMBER_PROGRESS_LOCATION_ACCOUNT_IDS={str(admin.pk)}):
            self.assert_admin(admin_client, progress=True, locations=True)
        root = self.chat_user("root@example.test", "d")
        root.is_superuser = True
        root.save(update_fields=["is_superuser"])
        self.assert_admin(self.account_client(root), progress=True)

    def test_other_points_admin_roles_are_refused(self):
        for key, role in (("e", "portfolio_lead"), ("f", "partner")):
            with self.subTest(role=role):
                self.assert_refused(self.account_client(self.chat_user(f"{role}@example.test", key, role=role)))

    def test_inactive_and_unlinked_points_admins_are_refused(self):
        inactive = self.chat_user("inactive@example.test", "g", role="committee")
        PointsAdmin.objects.filter(user=inactive).update(is_active=False)
        self.assert_refused(self.account_client(inactive))

        unlinked = self.chat_user("unlinked@example.test", "h")
        unlinked.slack_id = "UHHHHHHHH"
        unlinked.save(update_fields=["slack_id"])
        PointsAdmin.objects.create(slack_user_id="UHHHHHHHH", user=None, role="committee", is_active=True)
        self.assert_refused(self.account_client(unlinked))

    def test_chat_owners_and_admins_without_points_admin_are_refused(self):
        # The intended change: Chat appointments no longer open the CRM.
        for key, role in (("i", "owner"), ("j", "admin")):
            with self.subTest(role=role):
                user = self.chat_user(f"chat-{role}@example.test", key)
                ChatRole.objects.create(user=user, role=role)
                self.assert_refused(self.account_client(user))

    def test_committee_sessions_off_their_own_verified_installation_are_refused(self):
        pending = self.chat_user("pending@example.test", "k", role="committee", device_status="pending")
        self.assert_refused(self.account_client(pending))

        revoked = self.chat_user("revoked@example.test", "l", role="committee")
        revoked_client = self.account_client(revoked)
        CommunityChatDevice.objects.filter(user=revoked).update(revoked_at=timezone.now())
        self.assert_refused(revoked_client)

        borrowed = self.chat_user("borrowed@example.test", "m", role="committee")
        member_installation = CommunityChatDevice.objects.get(user=self.member).installation_id
        self.assert_refused(self.account_client(borrowed, installation_id=member_installation))

    def test_jwt_only_sessions_are_refused(self):
        client = APIClient()
        client.force_authenticate(user=self.admin)
        self.assert_refused(client)

    def test_signed_out_requests_are_refused(self):
        for path in ("overview/", "access/"):
            self.assertIn(APIClient().get(PREFIX + path).status_code, (401, 403))
        self.assertIn(APIClient().get(ADMIN_ACCESS).status_code, (401, 403))

    def test_with_the_flag_off_admins_get_404_and_everyone_else_403(self):
        with override_settings(COMMUNITY_CHAT_CRM_ENABLED=False):
            admin = self.client.get(PREFIX + "overview/")
            member = self.member_client.get(PREFIX + "overview/")
            admin_access = self.client.get(ADMIN_ACCESS).json()
            member_access = self.member_client.get(ADMIN_ACCESS).json()
        self.assertEqual((admin.status_code, admin.json()["error"]), (404, "crm_disabled"))
        self.assertEqual((member.status_code, member.json()["error"]), (403, "not_authorised"))
        self.assertEqual(admin_access, {"is_admin": True, "sections": ["shop", "team"], "can_access_projects": False})
        self.assertEqual(member_access, {"is_admin": False, "sections": []})


@crm_enabled
class RouteAuditDatabaseTests(CrmApiMixin, TestCase):
    """Every method of every CRM route refuses a signed-in member, flag on or off."""

    def test_members_get_403_from_every_route_and_method(self):
        routes = list(crm_routes())
        self.assertIn("studio/deals/", {path for path, _ in routes})
        checked = 0
        for enabled in (True, False):
            with override_settings(COMMUNITY_CHAT_CRM_ENABLED=enabled, STUDIO_SALES_ENABLED=enabled):
                for path, view in routes:
                    if view in OPEN_VIEWS:
                        continue
                    for method in METHODS:
                        if not hasattr(view, method):
                            continue
                        with self.subTest(enabled=enabled, method=method, path=path):
                            response = getattr(self.member_client, method)(PREFIX + path, {}, format="json")
                            self.assertEqual(response.status_code, 403)
                            self.assertEqual(response.json()["error"], "not_authorised")
                        checked += 1
        self.assertGreater(checked, 60)

    def test_the_open_views_reveal_nothing_to_members(self):
        self.assertEqual(
            self.member_client.get(PREFIX + "access/").json(),
            {"enabled": True, "can_view": False, "can_send": False, "can_manage_deliverability": False,
                'campaign_features': {'waves': False, 'preflight': False, 'roo_draft': False, 'auto_reminders': False}, "luma_sync": None, "channels": None},
        )
        self.assertEqual(self.member_client.get(ADMIN_ACCESS).json(), {"is_admin": False, "sections": []})


@crm_enabled
class ServiceGuardDatabaseTests(CrmApiMixin, TestCase):
    """The services refuse a real non-admin account and write nothing."""

    def test_non_admin_actors_change_nothing(self):
        now = timezone.now()
        contact = make_contact("ada@example.com", first_name="Ada")
        segment = Segment.objects.create(name="Founders", definition={"match": "all", "rules": [], "exclude": []})
        blast = Blast.objects.create(purpose=Blast.Purpose.MARKETING, channels=["email"], created_by=self.admin)
        calls = {
            "create_contact": lambda: services.create_contact({"email": "new@example.com"}, actor=self.member, now=now),
            "update_contact": lambda: services.update_contact(
                contact.pk, {"city": "Melbourne"}, actor=self.member, now=now
            ),
            "stop_messaging": lambda: services.stop_messaging(
                contact.pk, ["email"], reason="", actor=self.member, now=now
            ),
            "save_segment": lambda: services.save_segment(segment, {"name": "Renamed"}, actor=self.member, now=now),
            "delete_segment": lambda: services.delete_segment(segment, actor=self.member),
            "save_blast_draft": lambda: services.save_blast_draft(
                blast, {"email": {"subject": "Hi"}}, actor=self.member, now=now
            ),
            "start_upload_import": lambda: contact_import.start_upload_import(
                file_name="people.csv", consent="none", column_plan={"Email": "email"}, actor=self.member
            ),
            "queue_blast": lambda: blasts.queue_blast(
                blast.pk, confirm={"email": 0}, idempotency_key="key-member", actor=self.member
            ),
            "cancel_blast": lambda: blasts.cancel_blast(blast.pk, actor=self.member),
            "send_tests": lambda: blasts.send_tests(blast.pk, ["email"], user=self.member),
        }
        for name, call in calls.items():
            with self.subTest(entry_point=name), self.assertRaises(AdminError):
                call()
        self.assertFalse(Contact.objects.filter(email="new@example.com").exists())
        contact.refresh_from_db()
        self.assertEqual((contact.city, contact.email_status), ("", Contact.EmailStatus.ACTIVE))
        self.assertEqual(Segment.objects.get(pk=segment.pk).name, "Founders")
        blast.refresh_from_db()
        self.assertEqual((blast.subject, blast.status), ("", Blast.Status.DRAFT))
        self.assertFalse(CrmAuditEvent.objects.exists())


@crm_enabled
class OverviewDatabaseTests(CrmApiMixin, TestCase):
    def test_segments_email_and_recent_activity(self):
        now = timezone.now()
        big = Segment.objects.create(name="Founders", definition={}, last_count=842)
        Segment.objects.create(name="Never counted", definition={})
        Segment.objects.create(name="Speakers", definition={}, last_count=12)
        small = Segment.objects.create(name="Volunteers", definition={}, last_count=3)
        Segment.objects.filter(pk=small.pk).update(updated_at=now - timedelta(days=10))

        blast = Blast.objects.create(
            purpose=Blast.Purpose.MARKETING, channels=["email", "sms"], subject="October update",
            status=Blast.Status.SENT, created_by=self.admin,
        )
        statuses = ["sent", "delivered", "read", "bounced", "undelivered", "failed", "queued", "unknown"]
        for index, status in enumerate(statuses):
            person = make_contact(f"person{index}@example.com", phone_e164=f"+6141234567{index}")
            BlastDelivery.objects.create(
                blast=blast, contact=person, channel="email", address=person.email,
                consent_basis="explicit", status=status,
            )
            BlastDelivery.objects.create(
                blast=blast, contact=person, channel="sms", address=person.phone_e164,
                consent_basis="event_registration", status="sent",
            )
        old_person = make_contact("old@example.com")
        old_row = BlastDelivery.objects.create(
            blast=blast, contact=old_person, channel="email", address=old_person.email,
            consent_basis="explicit", status="sent",
        )
        BlastDelivery.objects.filter(pk=old_row.pk).update(created_at=now - timedelta(days=31))

        def logged(minutes_ago, **fields):
            row = CrmAuditEvent.objects.create(**fields)
            CrmAuditEvent.objects.filter(pk=row.pk).update(created_at=now - timedelta(minutes=minutes_ago))

        for minutes in (1, 31, 61):
            logged(minutes, action="sync", target_type="luma_calendar", detail={})
        logged(2, action="edit", target_type="blast", target_id=str(blast.pk), actor=self.admin,
               detail={"operation": "update", "fields": ["email"]})
        logged(3, action="import", target_type="contact_import", actor=self.admin,
               detail={"operation": "start", "counts": {}})
        logged(4, action="send", target_type="blast", target_id=str(blast.pk), actor=self.admin,
               detail={"operation": "queue", "channels": {"email": 5}})
        logged(5, action="opt_out", target_type="contact", actor=self.admin, detail={"channels": ["sms"]})
        logged(6, action="import", target_type="contact_import", actor=self.admin,
               detail={"operation": "finish", "dry_run": False, "counts": {"created": 20, "updated": 4}})
        logged(7, action="import", target_type="contact_import", detail={"created": 2, "rows": 2})
        logged(8, action="edit", target_type="segment", actor=self.admin, detail={"operation": "create"})

        body = self.client.get(PREFIX + "overview/").json()
        self.assertEqual(body["segments"]["total"], 4)
        self.assertEqual(body["segments"]["updated_last_7_days"], 3)
        self.assertEqual(
            body["segments"]["top"],
            [
                {"id": str(big.pk), "name": "Founders", "last_count": 842},
                {"id": str(Segment.objects.get(name="Speakers").pk), "name": "Speakers", "last_count": 12},
                {"id": str(small.pk), "name": "Volunteers", "last_count": 3},
            ],
        )
        # Five reached the provider (the 31-day-old row is outside the window); two never arrived.
        self.assertEqual(body["email_30d"], {"sent": 5, "delivery_rate": 0.6})
        self.assertEqual(
            [row["summary"] for row in body["recent_activity"]],
            [
                "Luma sync",
                'Campaign "October update" sent',
                "Contact opted out",
                "24 contacts imported",
                "2 contacts imported",
            ],
        )
        first = body["recent_activity"][1]
        self.assertEqual(set(first), {"action", "created_at", "actor_name", "summary"})
        self.assertEqual(first["action"], "send")
        self.assertIsNone(body["recent_activity"][0]["actor_name"])
        self.assertIn("contacts", body)

    def test_an_empty_crm(self):
        body = self.client.get(PREFIX + "overview/").json()
        self.assertEqual(body["segments"], {"total": 0, "updated_last_7_days": 0, "top": []})
        self.assertEqual(body["email_30d"], {"sent": 0, "delivery_rate": None})
        self.assertEqual(body["recent_activity"], [])
