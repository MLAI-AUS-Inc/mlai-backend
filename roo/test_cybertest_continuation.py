"""A paid check that carries on after its founder has left (no database, no network)."""
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from roo import cybertest_continuation as continuation
from roo import cybertest_github as github
from roo.cybertest_entry import OWNER, READER, EntryError
from roo.cybertest_personal_scope import workspace_id
from roo.cybertest_policy import CheckoutError

COMPANY = '10000000-0000-4000-8000-000000000001'
WORKSPACE = '20000000-0000-4000-8000-000000000001'
NOW = datetime(2027, 1, 5, 9, 0, tzinfo=dt_timezone.utc)


def receipt(**values):
    """A paid basic check that its founder allowed to carry on alone."""
    user = SimpleNamespace(pk=7, is_active=True, community_chat_profile_id=uuid4())
    return SimpleNamespace(**{**dict(
        pk=uuid4(), audit_id=uuid4(), user=user, user_id=7, test_mode=True, status='started', settlement=None,
        phase_contract={'phase': 'basic'}, pricing_snapshot={'continues_alone': True}, expires_at=NOW,
        delivery_evidence=None,
        binding={'mlai_user_id': '7', 'mlai_company_id': COMPANY, 'workspace_id': WORKSPACE, 'repository': 'acme/site',
                 'repository_id': '11', 'github_actor_id': '99'}), **values})


class StillOpenTests(SimpleTestCase):
    def open(self, now=NOW, **values):
        return continuation.still_open(receipt(**values), now)

    def test_a_paid_check_stays_open_until_it_settles_or_seven_days_pass(self):
        self.assertTrue(self.open())
        self.assertTrue(self.open(status='charged'))
        self.assertTrue(self.open(now=NOW + timedelta(days=7) - timedelta(seconds=1)))
        self.assertFalse(self.open(now=NOW + timedelta(days=7)))
        self.assertFalse(self.open(settlement={'basis': 'phase_delivered'}))
        for status in ('quoted', 'authorized', 'refunded', 'cancelled'):
            self.assertFalse(self.open(status=status), status)

    def test_only_what_the_founder_agreed_to_is_open(self):
        for snapshot in ({}, None, {'continues_alone': False}, {'continues_alone': 'true'}):
            self.assertFalse(self.open(pricing_snapshot=snapshot), snapshot)
        self.assertFalse(self.open(phase_contract={'phase': 'upgrade'}))
        self.assertFalse(self.open(phase_contract={}))

    def test_a_free_check_carries_on_from_its_saved_partial_report(self):
        paused = dict(pricing_snapshot={'continues_alone': True, 'sponsored': True},
                      settlement={'basis': 'sponsored_not_delivered'}, delivery_evidence={'report': {'persisted': True}})
        self.assertTrue(self.open(**paused))
        self.assertFalse(self.open(**paused, now=NOW + timedelta(days=7)))
        for change in ({'delivery_evidence': {'report': {'persisted': False}}}, {'delivery_evidence': None},
                       {'settlement': {'basis': 'phase_delivered'}}, {'pricing_snapshot': {'continues_alone': True}}):
            self.assertFalse(self.open(**{**paused, **change}), change)


@override_settings(CYBERTEST_CARRY_ON_ALONE_ENABLED=True, CYBERTEST_BILLING_MODE='test',
                   CYBERTEST_PHASED_SCANS_ENABLED=True, CYBERTEST_BILLING_API_KEY='k' * 40)
class CarryOnTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.row = receipt()
        self.lent = {'github': {'login': 'sam'}, 'token': 'ghs_read', 'expires_at': None}
        self.identity = {'user_id': '7', 'company_id': COMPANY, 'workspace_id': WORKSPACE, 'company_name': 'Acme'}
        self.enterContext(patch.object(continuation.timezone, 'now', return_value=NOW))
        self.rows = self.enterContext(patch.object(continuation.checkout, '_get', side_effect=lambda pk: self.row))
        self.enterContext(patch.object(continuation.entry, '_check_company_rollout'))
        self.company = self.enterContext(patch.object(
            continuation.entry, 'company_identity', side_effect=lambda *args, **kwargs: dict(self.identity)))
        self.github = self.enterContext(patch.object(
            continuation.cybertest_github, 'carry_on', side_effect=lambda binding: dict(self.lent)))

    def ask(self, **values):
        return continuation.carry_on(self.row.pk, values.get('audit_id', self.row.audit_id))

    def refused(self, code, **values):
        with self.assertRaises((CheckoutError, EntryError)) as caught:
            self.ask(**values)
        self.assertEqual(caught.exception.code, code)

    def test_lends_the_receipts_own_project_to_its_payer(self):
        self.assertEqual(self.ask(), {'identity': self.identity, **self.lent})
        self.github.assert_called_once_with(self.row.binding)
        self.company.assert_called_with(self.row.user, COMPANY, provision=False)

    def test_switched_off_reads_no_receipt(self):
        with self.settings(CYBERTEST_CARRY_ON_ALONE_ENABLED=False):
            self.refused('CARRY_ON_UNAVAILABLE')
        self.rows.assert_not_called()

    def test_a_closed_receipt_or_another_check_never_reaches_github(self):
        self.refused('AUDIT_MISMATCH', audit_id=uuid4())
        self.row.settlement = {'basis': 'phase_delivered'}
        self.refused('CHECK_CLOSED')
        self.row = receipt(test_mode=False)
        self.refused('QUOTE_MODE_CHANGED')
        self.github.assert_not_called()

    def test_the_payer_must_still_be_the_owner_of_this_workspace(self):
        self.row = receipt(user=None)
        self.refused('WRONG_ACCOUNT')
        self.row = receipt()
        self.row.user.is_active = False
        self.refused('WRONG_ACCOUNT')
        self.row = receipt()
        self.assertNotIn('role', self.identity)
        self.assertEqual(self.ask()['token'], 'ghs_read')
        self.identity['role'] = OWNER
        self.assertEqual(self.ask()['identity'], {k: v for k, v in self.identity.items() if k != 'role'})
        self.github.reset_mock()
        self.identity['role'] = READER
        self.refused('ACCESS_CHANGED')
        self.identity.update(role=OWNER, workspace_id=str(uuid4()))
        self.refused('ACCESS_CHANGED')
        self.company.side_effect = EntryError('COMPANY_UNAVAILABLE', 'This company is unavailable.', 403)
        self.refused('COMPANY_UNAVAILABLE')
        self.company.side_effect = PermissionDenied('Chat access is paused.')
        with self.assertRaises(PermissionDenied):
            self.ask()
        self.github.assert_not_called()

    def test_a_personal_review_belongs_to_its_member(self):
        own = workspace_id(self.row.user.community_chat_profile_id)
        self.row.binding.update(mlai_company_id=own, workspace_id=own)
        with patch.object(continuation.cybertest_personal, 'require_community_access') as access:
            self.assertEqual(self.ask()['identity'], {
                'user_id': '7', 'company_id': own, 'workspace_id': own, 'company_name': 'My security reviews'})
            access.assert_called_with(self.row.user)
            self.row.user.community_chat_profile_id = uuid4()
            self.refused('WRONG_ACCOUNT')
        self.company.assert_not_called()

    def test_a_stop_while_github_answers_gives_nothing_out(self):
        def stopped(binding):
            self.row.settlement = {'basis': 'model_usage_only'}
            return dict(self.lent)
        self.github.side_effect = stopped
        self.refused('CHECK_CLOSED')

    def test_only_the_scan_service_can_ask_and_not_too_often(self):
        url = f'/api/v1/points/cybertest/quotes/{self.row.pk}/carry-on/'
        body = {'audit_id': str(self.row.audit_id)}
        self.assertEqual(APIClient().post(url, body, format='json').status_code, 403)
        self.rows.assert_not_called()
        service = APIClient(headers={'X-Cybertest-Key': 'k' * 40})
        self.assertEqual(service.post(url, {**body, 'repository': 'acme/other'}, format='json').status_code, 400)
        answer = service.post(url, body, format='json')
        self.assertEqual((answer.status_code, answer.json()['token']), (200, 'ghs_read'))
        self.assertEqual(answer['Cache-Control'], 'private, no-store')
        self.github.side_effect = EntryError('REPOSITORY_UNAVAILABLE', 'No longer shared.', 403)
        answer = service.post(url, body, format='json')
        self.assertEqual((answer.status_code, answer.json()['code']), (403, 'REPOSITORY_UNAVAILABLE'))
        self.assertEqual([service.post(url, body, format='json').status_code for _ in range(18)][-1], 429)

    def test_the_scan_service_can_always_end_the_access(self):
        url = f'/api/v1/points/cybertest/quotes/{self.row.pk}/carry-on/end/'
        body = {'audit_id': str(self.row.audit_id)}
        with patch.object(continuation, 'end', return_value={'ended': True}) as end:
            self.assertEqual(APIClient().post(url, body, format='json').status_code, 403)
            end.assert_not_called()
            service = APIClient(headers={'X-Cybertest-Key': 'k' * 40})
            self.assertEqual(service.post(url, {**body, 'ended': False}, format='json').status_code, 400)
            with self.settings(CYBERTEST_CARRY_ON_ALONE_ENABLED=False):
                answers = [service.post(url, body, format='json') for _ in range(25)]
            self.assertEqual({(answer.status_code, answer.json()['ended']) for answer in answers}, {(200, True)})
            nothing = {'needs_founder': False, 'ended_early': False}
            end.assert_called_with(self.row.pk, body['audit_id'], **nothing)
            for reason in nothing:
                for said, meant in ((True, True), (False, False), ('yes', False), (None, False)):
                    service.post(url, {**body, reason: said}, format='json')
                    end.assert_called_with(self.row.pk, body['audit_id'], **{**nothing, reason: meant})


class EndTests(SimpleTestCase):
    """What a founder who was told that they can leave hears in the end."""

    def told(self, *, row=None, **said):
        row = row or receipt()
        row.save = Mock()
        with (patch.object(continuation.checkout, '_get', return_value=row),
              patch.object(continuation.timezone, 'now', return_value=NOW),
              patch.object(continuation.notices, 'enqueue') as enqueue):
            for _ in range(2):
                self.assertEqual(continuation.end.__wrapped__(row.pk, row.audit_id, **said), {'ended': True})
        self.assertIs(row.pricing_snapshot['continues_alone'], False)
        row.save.assert_called_once_with(update_fields=['pricing_snapshot', 'updated_at'])
        return [call.args for call in enqueue.call_args_list]

    def test_one_message_at_most(self):
        self.assertEqual(self.told(), [])
        for reason, kind in (('needs_founder', continuation.notices.WAITING_TYPE),
                             ('ended_early', continuation.notices.ENDED_TYPE)):
            row = receipt()
            self.assertEqual(self.told(row=row, **{reason: True}), [(row, kind)])

    def test_the_receipt_decides_what_is_still_true(self):
        def settled(basis, status):
            return receipt(settlement={'basis': basis, 'delivery': {'status': status}})
        self.assertEqual(self.told(row=settled('model_usage_only', 'partial'), needs_founder=True), [])
        for basis in ('model_usage_only', 'double_check_not_delivered', 'sponsored_not_delivered'):
            self.assertEqual(len(self.told(row=settled(basis, 'partial'), ended_early=True)), 1, basis)
        self.assertEqual(self.told(row=settled('phase_delivered', 'full'), ended_early=True), [])


class Answer(SimpleNamespace):
    def __init__(self, status=200, body=None):
        super().__init__(status_code=status, headers={}, json=lambda: body)


class LentProjectTests(SimpleTestCase):
    """What GitHub has to say before a token leaves the backend."""
    BINDING = {'repository': 'acme/site', 'repository_id': '11', 'github_actor_id': '99'}

    def setUp(self):
        self.answers = {
            'repos/acme/site/installation': Answer(body={'id': 501, 'suspended_at': None, 'permissions': {'contents': 'write'}}),
            'installation/repositories': Answer(body={'total_count': 1, 'repositories': [
                {'id': 11, 'full_name': 'acme/site', 'private': True}]}),
            'user/99': Answer(body={'id': 99, 'login': 'sam'}),
            'repos/acme/site/collaborators/sam/permission': Answer(body={'permission': 'read', 'user': {'id': 99}}),
        }
        self.asked = []
        self.enterContext(patch.object(github.access, 'github_app_jwt_headers', return_value={'Authorization': 'Bearer app'}))
        self.enterContext(patch.object(github.access.http_client, 'request', side_effect=self.answer))
        self.token = SimpleNamespace(token='ghs_read', expires_at=NOW)
        self.mint = self.enterContext(patch.object(
            github.github_app, 'create_installation_access_token', side_effect=lambda **kwargs: self.token))

    def answer(self, method, url, headers, **request):
        path = url.removeprefix('https://api.github.com/')
        self.asked.append((method, path, headers['Authorization'].removeprefix('Bearer ')))
        self.assertFalse(request['allow_redirects'])
        return self.answers[path]

    def refused(self, code='REPOSITORY_UNAVAILABLE', **binding):
        with self.assertRaises(EntryError) as caught:
            github.carry_on({**self.BINDING, **binding})
        self.assertEqual(caught.exception.code, code)

    def test_one_read_only_token_for_this_project_and_its_founder(self):
        self.assertEqual(github.carry_on(self.BINDING), {
            'github': {'connected': True, 'login': 'sam', 'github_user_id': '99',
                       'repositories': [{'repository_id': '11', 'full_name': 'acme/site', 'private': True}]},
            'token': 'ghs_read', 'expires_at': NOW.isoformat()})
        self.mint.assert_called_once_with(installation_id='501', repository='acme/site', repository_id=11,
                                          permission_mode='read', contents_only=True, use_cache=False)
        self.assertEqual([who for _, _, who in self.asked], ['app', 'ghs_read', 'ghs_read', 'ghs_read'])

    def test_a_renamed_project_is_found_by_its_number(self):
        self.answers['repositories/11/installation'] = self.answers['repos/acme/site/installation']
        self.answers['repos/acme/site/installation'] = Answer(301, {'url': 'https://elsewhere.invalid/installation'})
        self.answers['installation/repositories'] = Answer(body={'total_count': 1, 'repositories': [
            {'id': 11, 'full_name': 'acme/new-site', 'private': True}]})
        self.answers['repos/acme/new-site/collaborators/sam/permission'] = Answer(
            body={'permission': 'admin', 'user': {'id': 99}})
        lent = github.carry_on(self.BINDING)
        self.assertEqual(lent['github']['repositories'][0]['full_name'], 'acme/new-site')
        self.assertEqual(self.mint.call_args.kwargs['repository_id'], 11)

    def test_an_app_that_lost_the_project_mints_nothing(self):
        for answer in (Answer(404), Answer(403), Answer(body={'id': 501, 'suspended_at': '2027-01-01T00:00:00Z', 'permissions': {'contents': 'read'}}),
                       Answer(body={'id': 501, 'suspended_at': None, 'permissions': {'metadata': 'read'}})):
            self.answers['repos/acme/site/installation'] = answer
            self.refused()
        for name in ('acme/..', 'acme/.', 'not a name', 'acme/site/installation'):
            self.refused(repository=name)
        self.mint.assert_not_called()

    def test_another_project_behind_the_token_is_refused(self):
        for rows in ([], [{'id': 12, 'full_name': 'acme/site', 'private': True}],
                     [{'id': 11, 'full_name': 'acme/site'}, {'id': 12, 'full_name': 'acme/other'}]):
            self.answers['installation/repositories'] = Answer(body={'total_count': len(rows), 'repositories': rows})
            self.refused()

    def test_a_founder_who_lost_the_project_is_refused(self):
        permission = 'repos/acme/site/collaborators/sam/permission'
        for body in ({'permission': 'none', 'user': {'id': 99}}, {'permission': 'read', 'user': {'id': 100}},
                     {'permission': 'read', 'user': None}):
            self.answers[permission] = Answer(body=body)
            self.refused()
        self.answers[permission] = Answer(404)
        self.refused()
        for account in (Answer(404), Answer(body={'id': 100, 'login': 'sam'}), Answer(body={'id': 99, 'login': ''})):
            self.answers['user/99'] = account
            self.refused()

    def test_a_service_that_is_away_can_be_asked_again(self):
        for path in list(self.answers):
            before = self.answers[path]
            self.answers[path] = Answer(502)
            self.refused('GITHUB_UNAVAILABLE')
            self.answers[path] = before
        for status, code in ((None, 'GITHUB_UNAVAILABLE'), (500, 'GITHUB_UNAVAILABLE'), (422, 'REPOSITORY_UNAVAILABLE')):
            self.mint.side_effect = github.github_app.GitHubAppTokenError('no', status_code=status)
            self.refused(code)
