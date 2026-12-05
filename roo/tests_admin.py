from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import TestCase

from .admin import PointsAdminAdmin
from .models import PointsAdmin


User = get_user_model()


class PointsAdminAdminTests(TestCase):
    def setUp(self):
        self.model_admin = PointsAdminAdmin(PointsAdmin, admin.site)

    def test_admin_name_uses_linked_user_full_name(self):
        user = User.objects.create_user(
            email='jane@example.com',
            first_name='Jane',
            last_name='Admin',
            slack_id='UADMINNAME',
        )
        points_admin = PointsAdmin.objects.create(
            slack_user_id='UADMINNAME',
            user=user,
            role='admin',
        )

        self.assertEqual(self.model_admin.admin_name(points_admin), 'Jane Admin')

    def test_admin_name_falls_back_to_email_when_user_has_no_name(self):
        user = User.objects.create_user(
            email='nameless@example.com',
            slack_id='UNAMELESS',
        )
        points_admin = PointsAdmin.objects.create(
            slack_user_id='UNAMELESS',
            user=user,
            role='admin',
        )

        self.assertEqual(self.model_admin.admin_name(points_admin), 'nameless@example.com')

    def test_admin_name_falls_back_to_slack_id_without_user(self):
        points_admin = PointsAdmin.objects.create(
            slack_user_id='UNOLINK',
            role='admin',
        )

        self.assertEqual(self.model_admin.admin_name(points_admin), 'UNOLINK')

    def test_changelist_uses_admin_name_as_primary_link_and_keeps_existing_fields(self):
        self.assertEqual(
            self.model_admin.list_display,
            ('admin_name', 'slack_user_id', 'role', 'portfolio', 'is_active', 'created_at'),
        )
        self.assertEqual(self.model_admin.list_display_links, ('admin_name',))


class PointsAdminRemovalTests(TestCase):
    """Django admin removes points admins without deleting their team history."""

    def setUp(self):
        from django.test import Client

        self.owner = User.objects.create_superuser(email='owner@example.test', password='x')
        self.client = Client()
        self.client.force_login(self.owner)
        self.member = User.objects.create_user(email='ops@example.test', first_name='Ops', slack_id='UOPS')
        self.row = PointsAdmin.objects.create(slack_user_id='UOPS', user=self.member, role='committee',
                                              portfolio='ops')
        from .models import CommitteePortfolioMembership

        self.membership = CommitteePortfolioMembership.objects.create(points_admin=self.row, portfolio='ops')
        self.url = '/admin/roo/pointsadmin/'

    def test_remove_action_deactivates_ends_teams_and_keeps_history(self):
        from crm.models import CrmAuditEvent

        response = self.client.post(self.url, {
            'action': 'remove_points_admins', '_selected_action': [self.row.pk],
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.row.refresh_from_db()
        self.membership.refresh_from_db()
        self.assertFalse(self.row.is_active)
        self.assertIsNone(self.row.portfolio)
        self.assertIsNotNone(self.membership.ended_at)
        self.assertEqual(self.membership.ended_by, self.owner)
        audit = CrmAuditEvent.objects.get(target_type='admin_team_member', target_id=str(self.row.pk))
        self.assertEqual(audit.detail['change'], 'remove')

    def test_reactivate_action_restores_the_role_without_teams(self):
        self.client.post(self.url, {'action': 'remove_points_admins', '_selected_action': [self.row.pk]})
        self.client.post(self.url, {'action': 'reactivate_points_admins', '_selected_action': [self.row.pk]})
        self.row.refresh_from_db()
        self.assertTrue(self.row.is_active)
        self.assertEqual(self.row.role, 'committee')
        self.assertFalse(self.row.portfolio_memberships.filter(ended_at__isnull=True).exists())
        self.assertEqual(self.row.portfolio_memberships.count(), 1)

    def test_superuser_can_remove_their_own_row(self):
        own = PointsAdmin.objects.create(slack_user_id='UOWNER', user=self.owner, role='admin')
        self.client.post(self.url, {'action': 'remove_points_admins', '_selected_action': [own.pk]})
        own.refresh_from_db()
        self.assertFalse(own.is_active)

    def test_unticking_is_active_on_the_change_page_removes_the_same_way(self):
        change_url = f'{self.url}{self.row.pk}/change/'
        page = self.client.get(change_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Team memberships')
        response = self.client.post(change_url, {
            'slack_user_id': 'UOPS', 'user': self.member.pk, 'role': 'committee',
            'added_by_slack_id': '', 'weekly_allowance': 100,
            'portfolio_memberships-TOTAL_FORMS': '1', 'portfolio_memberships-INITIAL_FORMS': '1',
            'portfolio_memberships-MIN_NUM_FORMS': '0', 'portfolio_memberships-MAX_NUM_FORMS': '1000',
            'portfolio_memberships-0-id': self.membership.pk,
            'portfolio_memberships-0-points_admin': self.row.pk,
        })
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context.get('errors'))
        self.row.refresh_from_db()
        self.membership.refresh_from_db()
        self.assertFalse(self.row.is_active)
        self.assertIsNotNone(self.membership.ended_at)

    def test_delete_is_not_offered(self):
        self.assertEqual(self.client.get(f'{self.url}{self.row.pk}/delete/').status_code, 403)
        page = self.client.get(self.url)
        self.assertNotContains(page, 'value="delete_selected"')
        self.assertContains(page, 'value="remove_points_admins"')
