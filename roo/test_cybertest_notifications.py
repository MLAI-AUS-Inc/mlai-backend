"""Private report notification boundaries, using synthetic evidence and transport."""
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import cybertest_notifications as notices, cybertest_open_payments as open_payments
from .cybertest_models import CybertestCheckout
from .cybertest_policy import CheckoutError
from .test_cybertest_delivery import basic, upgrade


AUDIT = UUID('00000000-0000-4000-8000-000000000002')
CHECKOUT = UUID('00000000-0000-4000-8000-000000000001')
COMPANY = '00000000-0000-4000-8000-000000000003'
WORKSPACE = '00000000-0000-4000-8000-000000000004'
CHANNEL = '00000000-0000-4000-8000-000000000005'
KEY = '1' * 64


def receipt():
    return SimpleNamespace(audit_id=AUDIT, dispatched_at=timezone.now(), status='started',
                           phase_contract=basic(), settlement={'basis': 'sponsored_not_delivered'},
                           test_mode=False, user=SimpleNamespace(pk=42), user_id=42,
                           binding={'mlai_user_id': '42', 'mlai_company_id': COMPANY, 'workspace_id': WORKSPACE})


def proof(row):
    return {'auditId': str(AUDIT), 'planId': row.phase_contract['planId'],
            'report': {'persisted': True, 'sha256': '6'*64},
            'checks': [{'id': c['id'], 'status': 'completed'} for c in row.phase_contract['checks']]}


@override_settings(CYBERTEST_COMPLETION_NOTICES_ENABLED=True, COMMUNITY_CHAT_FRONTEND_URL='https://chat.mlai.au',
                   CYBERTEST_BILLING_API_KEY='synthetic-phase-service-key-not-secret')
class CompletionTests(SimpleTestCase):
    def test_service_route_rejects_browser_and_freeform_recipient(self):
        client = APIClient()
        url = f'/api/v1/points/cybertest/quotes/{CHECKOUT}/notify-complete/'
        body = {'audit_id': str(AUDIT), 'evidence': proof(receipt())}
        key = {'HTTP_X_CYBERTEST_KEY': 'synthetic-phase-service-key-not-secret'}
        with patch.object(notices, 'completed', return_value={'status': 'queued'}) as completed:
            self.assertEqual(client.post(url, body, format='json').status_code, 403)
            self.assertEqual(client.post(url, {**body, 'recipient': 'stranger'}, format='json', **key).status_code, 400)
            completed.assert_not_called()
            result = client.post(url, body, format='json', **key)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result['Cache-Control'], 'private, no-store')
            completed.assert_called_once_with(CHECKOUT, str(AUDIT), body['evidence'])

    def test_root_payer_receipt_is_unchanged_and_replay_uses_one_key(self):
        row = receipt()
        with patch.object(notices.checkout, '_get', return_value=row), patch.object(notices.ContentFactoryCallbackEvent.objects, 'get_or_create') as insert:
            for _ in range(2):
                self.assertEqual(notices.completed(CHECKOUT, str(AUDIT), proof(row)), {'status': 'queued'})
            self.assertEqual(insert.call_args_list[0], insert.call_args_list[1])
            self.assertEqual(insert.call_args.kwargs['event_id'], notices.PREFIX + str(AUDIT))
            for field in ('auditId', 'planId', 'checks', 'report'):
                evidence = proof(row)
                del evidence[field]
                with self.subTest(field=field), self.assertRaises(CheckoutError):
                    notices.completed(CHECKOUT, str(AUDIT), evidence)
            partial = proof(row)
            partial['checks'][0]['status'] = 'skipped'
            for attempt, data in ((str(CHECKOUT), proof(row)), (str(AUDIT), partial)):
                with self.assertRaises(CheckoutError):
                    notices.completed(CHECKOUT, attempt, data)
            self.assertEqual(insert.call_count, 2)
            self.assertEqual(row.settlement, {'basis': 'sponsored_not_delivered'})
            row.test_mode = True
            self.assertEqual(notices.completed(CHECKOUT, str(AUDIT), proof(row)), {'status': 'disabled'})
            self.assertEqual(insert.call_count, 2)

    @override_settings(APP_ENV='chat-staging', CYBERTEST_ENTRY_STAGING_ENABLED=True,
                       CYBERTEST_BILLING_MODE='test', CYBERTEST_STAGING_COMPLETION_NOTICES_ENABLED=True,
                       CYBERTEST_STAGING_COMPANY_IDS=[COMPANY], COMMUNITY_CHAT_FRONTEND_URL='https://chat-staging.mlai.au')
    def test_staging_notices_require_the_designated_test_receipt_and_sender(self):
        item = receipt()
        with patch.object(notices.ContentFactoryCallbackEvent.objects, 'get_or_create') as insert:
            self.assertEqual(notices.enqueue(item), {'status': 'disabled'})
            item.test_mode = True
            self.assertEqual(notices.enqueue(item), {'status': 'queued'})
            item.binding['mlai_company_id'] = str(WORKSPACE)
            self.assertEqual(notices.enqueue(item), {'status': 'disabled'})
            insert.assert_called_once()
        from agent_runtime.native_crypto import signing_key
        row = SimpleNamespace(event_type=notices.EVENT_TYPE, event_id=notices.PREFIX+str(AUDIT), job_id='', created_at=timezone.now())
        with (patch.object(notices, 'recipient', return_value=(COMPANY, (KEY,))),
              patch.object(notices.transport, 'notifier_key', return_value=signing_key('2'*64)) as key,
              patch.object(notices.transport, 'open_dm', return_value=CHANNEL) as open_dm,
              patch.object(notices.transport, 'post_event') as post):
            self.assertEqual(notices.send_claimed(row, MagicMock()), 'sent')
            key.assert_called_once_with(staging=True)
            self.assertTrue(open_dm.call_args.kwargs['staging'])
            self.assertTrue(post.call_args.kwargs['staging'])
            self.assertIn('https://chat-staging.mlai.au/', post.call_args.args[0]['content'])
        with override_settings(COMMUNITY_CHAT_RELAY_URL='wss://chat.mlai.au'):
            with self.assertRaises(notices.transport.NotificationTransportError):
                notices.transport.relay_origin(staging=True)
        with override_settings(COMMUNITY_CHAT_RELAY_URL='wss://chat-staging.mlai.au'):
            self.assertEqual(notices.transport.relay_origin(staging=True), 'https://chat-staging.mlai.au')
            with self.assertRaises(notices.transport.NotificationTransportError):
                notices.transport.relay_origin()

    def test_membership_and_workspace_are_revalidated_before_device_selection(self):
        row = receipt()
        company = SimpleNamespace(pk=COMPANY, organization_id='org', organization='active-org')
        with (patch.object(notices.CybertestCheckout.objects, 'select_related') as checkouts,
              patch.object(notices.VibeRaisingCompany.objects, 'select_related') as companies,
              patch.object(notices.CybertestCompanyBinding.objects, 'filter') as bindings,
              patch.object(notices, 'has_community_access', return_value=True) as member,
              patch.object(notices, 'user_may_use_organization', return_value=True) as org,
              patch.object(notices.CommunityChatDevice.objects, 'filter') as devices):
            checkouts.return_value.filter.return_value.first.return_value = row
            companies.return_value.filter.return_value.first.return_value = company
            bindings.return_value.exists.return_value = True
            devices.return_value.order_by.return_value.values_list.return_value = [KEY]
            self.assertEqual(notices.recipient(AUDIT), (COMPANY, (KEY,)))
            bindings.assert_called_once_with(company=company, workspace_id=WORKSPACE, is_active=True, verified_at__isnull=False)
            devices.assert_called_once_with(user=row.user, status=notices.DeviceBindingStatus.VERIFIED,
                                           revoked_at__isnull=True, verified_at__isnull=False)
            bindings.return_value.exists.return_value = False
            self.assertIsNone(notices.recipient(AUDIT))
            bindings.return_value.exists.return_value = True
            org.return_value = False
            self.assertIsNone(notices.recipient(AUDIT))
            org.return_value = True
            member.return_value = False
            self.assertIsNone(notices.recipient(AUDIT))
            member.return_value = True
            row.binding['mlai_user_id'] = 'other'
            self.assertIsNone(notices.recipient(AUDIT))
            self.assertEqual(devices.call_count, 1)

    def test_people_with_more_devices_than_a_message_holds_are_still_told(self):
        # Most recently used first, as the database returns them.
        recent = [f'{number:064x}' for number in (9, 2, 11, 4, 7, 1, 12, 3, 10, 5, 8, 6)]
        with patch.object(notices.CommunityChatDevice.objects, 'filter') as devices:
            order_by = devices.return_value.order_by
            order_by.return_value.values_list.return_value = recent
            chosen = notices.notice_devices(SimpleNamespace(pk=42))
            self.assertEqual(len(chosen), notices.MAX_DEVICES)
            self.assertEqual(set(chosen), set(recent[:notices.MAX_DEVICES]))
            # A retry signs the same message, so the order never depends on use.
            self.assertEqual(list(chosen), sorted(chosen))
            newest, *_ = order_by.call_args.args
            self.assertEqual((newest.expression.name, newest.descending, newest.nulls_last), ('last_seen_at', True, True))
            order_by.return_value.values_list.return_value = []
            self.assertEqual(notices.notice_devices(SimpleNamespace(pk=42)), ())

    def test_a_founder_hears_that_a_check_needs_them_or_that_it_ended_early(self):
        from agent_runtime.native_crypto import signing_key
        # Once a check has ended it needs nobody any more. That it ended early stays true.
        for kind, words, once_ended in ((notices.WAITING_TYPE, 'paused and needs you', 'skipped'),
                                        (notices.ENDED_TYPE, 'ended before it was finished', 'sent')):
            item = receipt()
            item.__dict__.update(settlement=None, pricing_snapshot={'continues_alone': False}, delivery_evidence=None,
                                 expires_at=timezone.now())
            with patch.object(notices.ContentFactoryCallbackEvent.objects, 'get_or_create') as insert:
                self.assertEqual(notices.enqueue(item, kind), {'status': 'queued'})
            row = SimpleNamespace(event_type=insert.call_args.kwargs['defaults']['event_type'],
                                  event_id=insert.call_args.kwargs['event_id'], job_id='', created_at=timezone.now())
            with (patch.object(notices, 'recipient', return_value=(COMPANY, (KEY,))),
                  patch.object(notices.CybertestCheckout.objects, 'filter') as receipts,
                  patch.object(notices.transport, 'notifier_key', return_value=signing_key('2'*64)),
                  patch.object(notices.transport, 'open_dm', return_value=CHANNEL),
                  patch.object(notices.transport, 'post_event') as post):
                receipts.return_value.first.return_value = item
                self.assertEqual(notices.send_claimed(row, MagicMock()), 'sent')
                content = post.call_args.args[0]['content']
                self.assertIn(words, content)
                self.assertIn(f'/my-startup/security/checks/{AUDIT}?company_id={COMPANY}', content)
                for ended in ({'settlement': {'basis': 'model_usage_only'}}, {'status': 'refunded'},
                              {'expires_at': timezone.now() - timedelta(days=7)}):
                    before = dict(item.__dict__)
                    item.__dict__.update(ended)
                    self.assertEqual(notices.send_claimed(row, MagicMock()), once_ended, (kind, ended))
                    item.__dict__.update(before)
                self.assertEqual(post.call_count, 1 if once_ended == 'skipped' else 4)

    def test_private_message_replay_after_lost_ack_and_revoked_device(self):
        from agent_runtime.native_crypto import signing_key
        row = SimpleNamespace(event_type=notices.EVENT_TYPE, event_id=notices.PREFIX+str(AUDIT), job_id='', created_at=timezone.now())
        claim = MagicMock()
        target = (COMPANY, (KEY,))
        with (patch.object(notices, 'recipient', return_value=target) as resolve,
              patch.object(notices.transport, 'notifier_key', return_value=signing_key('2'*64)),
              patch.object(notices.transport, 'open_dm', return_value=CHANNEL) as open_dm,
              patch.object(notices.transport, 'post_event') as post):
            self.assertEqual(notices.send_claimed(row, claim), 'sent')
            event = post.call_args.args[0]
            self.assertIn(f'/my-startup/security/checks/{AUDIT}?company_id={COMPANY}', event['content'])
            self.assertEqual([tag[1] for tag in event['tags'] if tag[0] == 'p'], [KEY])
            row.job_id = event['id']
            self.assertEqual(notices.send_claimed(row, claim), 'sent')
            self.assertEqual(post.call_args.args[0]['id'], row.job_id)
            resolve.side_effect = [target, None]
            self.assertEqual(notices.send_claimed(row, claim), 'skipped')
            self.assertEqual(post.call_count, 2)
            resolve.side_effect = None
            resolve.return_value = (COMPANY, ('3'*64,))
            self.assertEqual(notices.send_claimed(row, claim), 'skipped')
            self.assertEqual(post.call_count, 2)
            resolve.return_value = None
            self.assertEqual(notices.send_claimed(row, claim), 'skipped')
            self.assertEqual(open_dm.call_count, 4)

    def test_a_transient_transport_failure_keeps_the_leased_row_for_retry(self):
        now = timezone.now()
        row = SimpleNamespace(pk=1, event_id=notices.PREFIX + str(AUDIT), created_at=now)
        with (patch.object(notices.ContentFactoryCallbackEvent.objects, 'filter') as initial,
              patch.object(notices, 'send_claimed', side_effect=notices.transport.NotificationTransportError('temporary'))):
            pending = initial.return_value
            due = pending.filter.return_value
            due.order_by.return_value = [row]
            self.assertEqual(notices.drain()['retry'], 1)
            due.update.assert_not_called()
            row.created_at = now - timedelta(days=3)
            self.assertEqual(notices.drain()['skipped'], 1)
            due.update.assert_called_once()

    @override_settings(CYBERTEST_COMPLETION_NOTICES_ENABLED=True)
    def test_enabled_drain_satisfies_the_scheduler_runner_contract(self):
        from core.scheduling import run_runners
        with patch.object(notices.ContentFactoryCallbackEvent.objects, 'filter') as initial:
            initial.return_value.filter.return_value.order_by.return_value = []
            results, failures = run_runners([('security_review_notifications', notices.drain)])
        self.assertEqual(failures, [])
        self.assertEqual(results['security_review_notifications'],
                         {'status': 'completed', 'sent': 0, 'retry': 0, 'skipped': 0, 'superseded': 0})

    @override_settings(CYBERTEST_COMPLETION_NOTICES_ENABLED=False)
    def test_disabled_worker_and_test_receipts_send_nothing(self):
        self.assertEqual(notices.drain(), {'status': 'disabled'})
        self.assertEqual(notices.enqueue(receipt()), {'status': 'disabled'})


@override_settings(CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID='C0TESTOPS1',
                   CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
                                       'LOCATION': 'cybertest-open-payments'}})
class OpenPaymentAlertTests(SimpleTestCase):
    """Staff hear about a payment that nobody could settle, once a week, without founder details."""
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        self.row = CybertestCheckout(
            id=CHECKOUT, points=20, status='started', audit_id=AUDIT, test_mode=False,
            created_at=self.now - timedelta(days=9), phase_contract=basic(), pricing_snapshot={},
            binding={'repository': 'synthetic/private-project', 'mlai_user_id': '42', 'mlai_company_id': COMPANY})
        self.rows = self.enterContext(patch.object(open_payments, 'open_payments'))
        self.rows.return_value = [self.row]
        self.send = self.enterContext(patch('integrations.services.slack.SlackService.send_message',
                                            return_value=(True, '1.1')))

    def report(self, *, after=timedelta(0), logged=True):
        with self.assertLogs(open_payments.logger, 'ERROR') if logged else nullcontext():
            return open_payments.report(self.now + after)

    def test_one_stuck_payment_is_reported_once_a_week(self):
        self.assertEqual(self.report(), {'status': 'completed', 'open': 1, 'told': 1})
        self.assertEqual(self.report(after=timedelta(minutes=1), logged=False), {'status': 'completed', 'open': 1, 'told': 0})
        self.assertEqual(self.send.call_count, 1)
        with patch.object(cache, 'add', return_value=True) as add:
            self.report(after=timedelta(days=7))
        self.assertEqual(add.call_args.args[2], 7 * 86400)
        self.assertEqual(self.send.call_count, 2)

    def test_the_message_names_the_receipt_and_never_the_founder(self):
        self.report()
        channel, text = self.send.call_args.args
        self.assertEqual(channel, 'C0TESTOPS1')
        self.assertIn(str(CHECKOUT), text)
        self.assertIn('open for 9 days. It holds 20 Roo points and blocks a new check of that project.', text)
        for private in ('synthetic', 'private-project', COMPANY, WORKSPACE):
            self.assertNotIn(private, text)
        self.row.pricing_snapshot = {'sponsored': True}
        self.row.phase_contract = upgrade()
        self.assertIn('It holds no points and blocks another deeper check.', open_payments._text(self.row, 9))

    def test_a_failed_post_is_tried_again_within_the_hour(self):
        self.send.return_value = (False, None)
        with patch.object(cache, 'set', wraps=cache.set) as saved:
            self.assertEqual(self.report()['told'], 0)
        self.assertEqual(saved.call_args.args[2], 3600)
        self.send.side_effect = RuntimeError('synthetic outage')
        cache.clear()
        self.assertEqual(self.report()['told'], 0)

    @override_settings(CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID='')
    def test_without_an_ops_channel_it_is_logged_once_a_week(self):
        self.assertEqual(self.report(), {'status': 'completed', 'open': 1, 'told': 0})
        self.report(after=timedelta(minutes=1), logged=False)
        self.send.assert_not_called()

    def test_nothing_open_says_nothing_and_the_scheduler_runs_it(self):
        from core.management.commands import run_scheduled_discovery as scheduler
        from core.scheduling import run_runners
        self.rows.return_value = []
        results, failures = run_runners([('security_open_payments', scheduler.report_open_security_payments)])
        self.assertEqual((results['security_open_payments'], failures), ({'status': 'completed', 'open': 0, 'told': 0}, []))
        self.send.assert_not_called()
