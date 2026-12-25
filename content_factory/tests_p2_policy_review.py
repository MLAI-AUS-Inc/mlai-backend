"""Who may finish a try that went out, and that no clock but ours counts."""
from django.db import connections
from datetime import timedelta
from threading import Event, Thread
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings

from . import failure_policy_engine as engine
from .self_heal_testing import ALL_FLAGS_ON
from . import tests_p2_policy as policy_tests


@override_settings(**ALL_FLAGS_ON)
class PolicyReviewTests(TransactionTestCase):
    def setUp(self):
        self.helper = policy_tests.PolicyTests()
        self.helper.setUp()
        self.addCleanup(self.helper.doCleanups)
        self.now = self.helper.now

    def test_uncertain_attempt_still_reaches_the_forty_eight_hour_wall(self):
        run = self.helper.run_for()
        self.helper.seed(run, attempts=1, first_failed_at=(self.now-timedelta(hours=49)).isoformat(),
            pending_action={'state': 'uncertain', 'action': 'retry', 'attempt': 1,
                'lease_until': (self.now-timedelta(minutes=1)).isoformat()})
        decision = engine.decide(run, now=self.now)
        self.assertEqual((decision.action, decision.cap), ('stop', 'wall'))

    def test_expired_executor_cannot_complete_a_new_lease_for_the_same_attempt(self):
        if connection.vendor != 'postgresql':
            self.skipTest('Real independent transaction concurrency needs PostgreSQL.')
        run = self.helper.run_for()
        self.helper.seed(run, first_failed_at=(self.now-timedelta(minutes=1)).isoformat())
        first_entered, second_entered, release_first, release_second = Event(), Event(), Event(), Event()
        calls, errors = [], []
        def execute(current, decision, *, now):
            calls.append(decision.attempt)
            if len(calls) == 1:
                first_entered.set()
                release_first.wait(10)
                return {'status': 'queued'}
            second_entered.set()
            release_second.wait(10)
            return {'content_factory_transport_error': True}
        def invoke(now):
            close_old_connections()
            try:
                current = type(run).objects.select_related('organization').get(pk=run.pk)
                engine.apply(current, engine.decide(current, now=now), now=now)
            except BaseException as exc:
                errors.append(exc)
            finally:
                connections.close_all()
        with patch.object(engine, '_execute_run', side_effect=execute):
            first = Thread(target=invoke, args=(self.now,))
            first.start()
            self.assertTrue(first_entered.wait(10))
            second = Thread(target=invoke, args=(self.now+timedelta(minutes=3),))
            second.start()
            self.assertTrue(second_entered.wait(10))
            release_first.set()
            first.join(10)
            try:
                run.refresh_from_db()
                self.assertEqual(run.result['self_heal_v1']['pending_action']['state'], 'reserved')
                self.assertTrue(run.result['self_heal_v1']['pending_action'].get('claim'))
            finally:
                release_second.set()
                second.join(10)
        self.assertFalse(errors)
        self.assertEqual(calls, [1, 1])
        run.refresh_from_db()
        self.assertEqual(run.result['self_heal_v1']['pending_action']['state'], 'uncertain')

    def test_uncertain_transient_attempt_stops_after_twenty_four_hours(self):
        run = self.helper.run_for()
        self.helper.seed(run, attempts=1, first_failed_at=(self.now-timedelta(hours=25)).isoformat(),
            pending_action={'state': 'uncertain', 'action': 'retry', 'attempt': 1,
                            'lease_until': (self.now-timedelta(minutes=1)).isoformat()})
        decision = engine.decide(run, now=self.now)
        self.assertEqual((decision.action, decision.cap), ('stop', 'transient_elapsed'))

    def test_future_worker_clock_cannot_delay_first_retry_or_recovery_wall(self):
        run = self.helper.run_for(result={"first_failed_at": (self.now+timedelta(days=365)).isoformat()})
        decision = engine.decide(run, now=self.now)
        self.assertEqual(decision.at, self.now+timedelta(minutes=1))

    def test_old_or_wrong_cf_ack_keeps_same_policy_attempt_pending(self):
        run = self.helper.run_for()
        from dataclasses import replace
        decision = replace(engine.decide(run, now=self.now), at=self.now)
        ack = {'version': 1, 'run_id': run.run_id, 'key': f'{run.run_id}:1', 'intent': 'resume', 'state': 'accepted'}
        for response in ({'status': 'queued'}, {'status': 'queued', 'self_heal_resume': {**ack, 'key': 'foreign:1'}},
                         {'status': 'queued', 'self_heal_resume': {**ack, 'intent': 'rescan'}}):
            with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', return_value=response):
                self.assertEqual(engine._execute_run(run, decision, now=self.now)['dispatch_state'], 'pending')
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', return_value={'status': 'queued', 'self_heal_resume': ack}):
            self.assertEqual(engine._execute_run(run, decision, now=self.now)['self_heal_resume'], ack)

    def test_a_try_goes_out_with_its_key_and_leaves_the_worker_clock_alone(self):
        from types import SimpleNamespace
        from . import vibe_marketing_views as views
        run = self.helper.run_for()
        clock, request = run.updated_at, dict(run.run_request)
        accepted = {'version': 1, 'run_id': run.run_id, 'key': f'{run.run_id}:1', 'intent': 'resume', 'state': 'accepted'}
        response = SimpleNamespace(status_code=200, content=b'{}', json=lambda: {'status': 'queued', 'self_heal_resume': accepted})
        with patch.object(views, '_content_factory_remote_config', return_value={'enabled': True, 'base_url': 'https://fixture.invalid'}), \
                patch.object(views, '_content_factory_headers', return_value={}), \
                patch.object(views.http_client, 'post', return_value=response) as remote:
            outcome = engine._execute_run(run, engine.Decision('retry', None, 'backoff', 1, None, 'policy'), now=self.now)
        self.assertEqual(outcome['self_heal_resume'], accepted)
        self.assertEqual(remote.call_args.args, (f'https://fixture.invalid/api/runs/{run.run_id}/resume',))
        self.assertEqual(remote.call_args.kwargs['json'], {'self_heal_key': f'{run.run_id}:1'})
        run.refresh_from_db()
        self.assertEqual((run.updated_at, run.run_request), (clock, request))
