"""Real permission/view checks with no database, migrations, or external calls."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from .models import PointsAdmin
from .permissions import is_points_super_admin
from .views import CoworkingViewSet, PointsAdminViewSet


@override_settings(
    ROO_API_KEY='synthetic-roo-key', INTERNAL_API_KEY='synthetic-internal-key',
    MLAI_API_KEY='synthetic-website-key',
    POINTS_SUPER_ADMIN_SLACK_ID='UDEVADMIN', POINTS_SUPER_ADMIN_SLACK_TEAM_ID='TDEV',
)
class PointsAdminAuthorizationTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        manager_patch = patch('roo.views.PointsAdmin.objects')
        self.manager = manager_patch.start()
        self.addCleanup(manager_patch.stop)
        lookup_patch = patch('roo.views.PointsService.get_user_by_slack_id', return_value=None)
        self.lookup = lookup_patch.start()
        self.addCleanup(lookup_patch.stop)
        self.admin = PointsAdmin(slack_user_id='UTARGET', is_active=True, weekly_allowance=100)
        self.admin.save = Mock()
        self.manager.filter.return_value.first.return_value = self.admin
        self.manager.create.return_value = self.admin

    def request(self, method='post', *, user='UDEVADMIN', team='TDEV', key='synthetic-roo-key', superuser=False):
        actions = {'post': 'create', 'patch': 'partial_update', 'put': 'update', 'delete': 'destroy'}
        data = {'requester_slack_id': user, 'slack_team_id': team,
                'target_slack_id': 'UTARGET', 'weekly_allowance': 150}
        request = getattr(self.factory, method)(
            '/api/v1/points/admins/UTARGET/', data, format='json', HTTP_X_API_KEY=key,
        )
        if superuser:
            force_authenticate(request, user=SimpleNamespace(is_authenticated=True, is_active=True, is_superuser=True))
        return PointsAdminViewSet.as_view({method: actions[method]})(request, slack_user_id='UTARGET')

    def assert_no_changes(self):
        self.manager.assert_not_called()
        self.assertEqual(self.manager.mock_calls, [])
        self.lookup.assert_not_called()
        self.admin.save.assert_not_called()

    def test_configured_dev_and_existing_production_identity_can_mutate(self):
        for user, team in (('UDEVADMIN', 'TDEV'), ('U05QPB483K9', 'TPROD')):
            for method in ('post', 'patch', 'put', 'delete'):
                with self.subTest(user=user, method=method), override_settings(
                    POINTS_SUPER_ADMIN_SLACK_ID=user, POINTS_SUPER_ADMIN_SLACK_TEAM_ID=team,
                ):
                    self.admin.is_active = True
                    if method == 'post':
                        self.manager.filter.return_value.first.return_value = None
                    else:
                        self.manager.filter.return_value.first.return_value = self.admin
                    response = self.request(method, user=user, team=team)
                    self.assertEqual(response.status_code, 201 if method == 'post' else 200)
                    if method == 'post':
                        self.assertEqual(self.manager.create.call_args.kwargs['added_by_slack_id'], user)
                    elif method in ('patch', 'put'):
                        self.assertEqual(self.admin.weekly_allowance, 150)
                        self.admin.save.assert_called_with(update_fields=['weekly_allowance'])
                    else:
                        self.assertFalse(self.admin.is_active)
                        self.admin.save.assert_called_with(update_fields=['is_active'])

    def test_wrong_or_missing_identity_denied_before_database(self):
        for method in ('post', 'patch', 'put', 'delete'):
            for user, team in (('UOTHER', 'TDEV'), ('UDEVADMIN', 'TOTHER'),
                               ('UDEVADMIN', ''), ('', 'TDEV'), ('U05QPB483K9', 'TDEV')):
                with self.subTest(method=method, user=user, team=team):
                    response = self.request(method, user=user, team=team)
                    self.assertIn(response.status_code, (400, 403))
        self.assert_no_changes()

    def test_unset_or_malformed_configuration_denies_even_matching_request(self):
        for user, team in (('', 'TDEV'), ('UDEVADMIN', ''), (None, None),
                           ('<@UDEVADMIN>', 'TDEV'), ('B123', 'TDEV'), ('UDEVADMIN ', 'TDEV'),
                           ('UDEVADMIN,UOTHER', 'TDEV'), ('UDEVADMIN', 'CDEV'),
                           ('UDEVADMIN', 'TDEV,TOTHER')):
            with self.subTest(user=user, team=team), override_settings(
                POINTS_SUPER_ADMIN_SLACK_ID=user, POINTS_SUPER_ADMIN_SLACK_TEAM_ID=team,
            ):
                self.assertFalse(is_points_super_admin(user, team))
                for method in ('post', 'patch', 'put', 'delete'):
                    self.assertIn(self.request(method, user=user, team=team).status_code, (400, 403))
        self.assert_no_changes()

    def test_other_keys_and_django_superusers_cannot_bypass_service_auth(self):
        for method in ('post', 'patch', 'put', 'delete'):
            for key in ('synthetic-internal-key', 'synthetic-website-key', 'invalid', ''):
                with self.subTest(method=method, key=key):
                    self.assertIn(self.request(method, key=key, superuser=True).status_code, (401, 403))
            self.assertEqual(self.request(method, user='UOTHER', superuser=True).status_code, 403)
        self.assert_no_changes()

    def test_shared_service_keys_cannot_assert_actor(self):
        for name in ('INTERNAL_API_KEY', 'MLAI_API_KEY'):
            with self.subTest(name=name), override_settings(**{name: 'synthetic-roo-key'}):
                for method in ('post', 'patch', 'put', 'delete'):
                    self.assertIn(self.request(method).status_code, (401, 403))
        self.assert_no_changes()

    def test_read_access_keeps_existing_service_credentials(self):
        with patch.object(PointsAdminViewSet, 'get_queryset', return_value=[]):
            for key in ('synthetic-roo-key', 'synthetic-internal-key', 'synthetic-website-key'):
                with self.subTest(key=key):
                    request = self.factory.get('/api/v1/points/admins/', HTTP_X_API_KEY=key)
                    response = PointsAdminViewSet.as_view({'get': 'list'})(request)
                    self.assertEqual(response.status_code, 200)
        self.assert_no_changes()

    def test_django_role_helpers_are_independent(self):
        from .permissions import is_points_admin_user
        self.assertTrue(is_points_admin_user(SimpleNamespace(is_authenticated=True, is_superuser=True)))
        self.assertFalse(is_points_super_admin('UOTHER', 'TDEV'))
        self.assertFalse(is_points_super_admin('UDEVADMIN'))
        self.assertTrue(is_points_super_admin('UDEVADMIN', 'TDEV'))


@override_settings(
    ROO_API_KEY='test-roo', INTERNAL_API_KEY='test-internal', MLAI_API_KEY='test-website',
    COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID='TMLAI', POINTS_BOOTSTRAP_ADMIN_SLACK_IDS=['UACTOR'],
)
class CoworkingRosterTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.admins = self.enterContext(patch('roo.permissions.PointsAdmin.objects'))
        self.users = self.enterContext(patch('core.models.User.objects'))
        self.links = self.enterContext(patch('integrations.models.CommunityBridgeIdentityLink.objects'))
        self.direct = self.admins.select_related.return_value.filter.return_value.first
        self.direct.return_value = PointsAdmin(slack_user_id='UACTOR', role='committee')
        self.users.filter.return_value.first.return_value = None
        self.link = self.links.select_related.return_value.filter.return_value.first
        self.link.return_value = None
        self.account_role = self.admins.filter.return_value.values_list.return_value.first
        self.account_role.return_value = 'committee'
        self.user = SimpleNamespace(pk=1, community_chat_profile_id='profile', slack_id=None, is_active=True)

    def lookup(self, key='test-roo', team='TMLAI'):
        request = self.factory.get('/api/v1/points/admins/UACTOR/', {
            'purpose': 'coworking_checkin', 'slack_team_id': team,
        }, HTTP_X_API_KEY=key)
        return PointsAdminViewSet.as_view({'get': 'retrieve'})(request, slack_user_id='UACTOR')

    def book(self, action='book', key='test-roo', **overrides):
        from django.utils.timezone import now

        body = {'admin_slack_user_id': 'UACTOR', 'date': now().date().isoformat()}
        if action == 'book_many':
            body['target_slack_user_ids'] = ['UTARGET', 'UOTHER']
        else:
            body['slack_user_id'] = 'UTARGET'
        request = self.factory.post('/', {**body, **overrides}, format='json', HTTP_X_API_KEY=key)
        return CoworkingViewSet.as_view({'post': action})(request)

    def test_current_role_is_read_each_time_and_only_for_roo(self):
        for key in ('test-internal', 'test-website'):
            self.assertIn(self.lookup(key).status_code, (401, 403))
            self.assertIn(self.book(key=key).status_code, (401, 403))
        self.direct.assert_not_called()
        for active, role in ((True, 'committee'), (False, 'committee'), (True, 'admin')):
            self.direct.return_value.is_active = active
            self.direct.return_value.role = role
            response = self.lookup()
            self.assertEqual(response.status_code, 200 if active else 404)
            self.assertEqual(response['Cache-Control'], 'private, no-store')
            if active:
                self.assertEqual(response.data, {'role': role, 'slack_user_id': 'UACTOR', 'is_active': True})
        self.assertEqual(self.direct.call_count, 3)
        self.account_role.assert_not_called()

    def test_role_granted_before_slack_link_follows_the_account(self):
        self.direct.return_value = None
        self.assertEqual(self.lookup().status_code, 404)
        self.user.slack_id = 'UACTOR'
        self.users.filter.return_value.first.return_value = self.user
        self.assertEqual(self.lookup().data['role'], 'committee')
        self.users.filter.assert_called_with(slack_id='UACTOR')
        self.admins.filter.assert_called_once_with(user=self.user, slack_user_id='account:profile', is_active=True)
        self.account_role.return_value = None
        self.assertEqual(self.lookup().status_code, 404)

    def test_verified_bridge_link_is_workspace_scoped_and_conflicts_deny(self):
        self.direct.return_value = None
        self.link.return_value = SimpleNamespace(user_id=1, user=self.user)
        self.assertEqual(self.lookup(team='TOTHER').status_code, 404)
        self.assertEqual(self.lookup(team='').status_code, 404)
        self.link.assert_not_called()
        self.assertEqual(self.lookup().data['role'], 'committee')
        self.links.select_related.return_value.filter.assert_called_once_with(
            slack_workspace_id='TMLAI', slack_user_id='UACTOR', verified_at__isnull=False,
            revoked_at__isnull=True, user__isnull=False,
        )
        self.user.is_active = False
        self.assertEqual(self.lookup().status_code, 404)
        self.user.is_active = True
        self.user.slack_id = 'UOTHER'
        self.assertEqual(self.lookup().status_code, 404)
        self.user.slack_id = None
        self.users.filter.return_value.first.return_value = SimpleNamespace(pk=2)
        self.assertEqual(self.lookup().status_code, 404)
        self.account_role.assert_called_once()

    @patch('roo.views._book_coworking_user')
    @patch('roo.views.PointsService.get_user_by_slack_id')
    def test_removal_blocks_new_charges_even_after_an_earlier_grant(self, target, commit):
        from rest_framework.response import Response

        commit.return_value = Response({}, status=201)
        self.assertEqual(self.lookup().status_code, 200)
        self.direct.return_value.is_active = False
        self.assertEqual(self.book().status_code, 403)
        self.assertEqual(self.book('book_many').status_code, 403)
        self.assertEqual(self.book(target_profile_id='22222222-2222-2222-2222-222222222222').status_code, 403)
        self.direct.return_value.is_active = True
        self.direct.return_value.role = 'partner'
        self.assertEqual(self.book().status_code, 403)
        target.assert_not_called()
        commit.assert_not_called()
        self.direct.return_value.role = 'admin'
        self.assertEqual(self.book().status_code, 201)
        target.assert_called_once_with('UTARGET')
        self.assertEqual(commit.call_args.kwargs['created_by_slack_id'], 'UACTOR')
        self.assertIs(commit.call_args.kwargs['user'], target.return_value)

    @patch('roo.views._coworking_operation_receipt')
    @patch('roo.views._coworking_replay_response')
    @patch('roo.views._book_coworking_user')
    def test_revocation_does_not_repeat_or_undo_a_committed_booking(self, commit, replay, receipt):
        from rest_framework.response import Response

        self.direct.return_value.is_active = False
        receipt.return_value = ('operation', 'fingerprint', object())
        replay.return_value = Response({'operation_replayed': True})
        self.assertTrue(self.book().data['operation_replayed'])
        commit.assert_not_called()
