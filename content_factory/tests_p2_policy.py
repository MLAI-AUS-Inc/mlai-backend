"""Recovery schedules, limits, consent fences and durable idempotency."""
from django.db import connections
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import time
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from content_factory import failure_policy_engine as engine, channel_switch
from content_factory.self_heal_testing import ALL_FLAGS_ON, make_p2_org, make_run, make_named_legacy_org
from content_factory.models import OrganizationContentConfig
from workflow_runs.models import ContentFactoryRun


@override_settings(**ALL_FLAGS_ON)
class PolicyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.fixture = make_p2_org()
        self.org = self.fixture.organization
        self.now = timezone.now()

    def run_for(self, code='REVIEW_PROVIDER_UNAVAILABLE', **kwargs):
        result = {'error_code': code, **kwargs.pop('result', {})}
        return make_run(self.org, stamped=True, result=result, **kwargs)

    def seed(self, run, **values):
        receipt = {'version': 1, 'mode': 'policy', 'attempts': 0, 'first_failed_at': self.now.isoformat(),
                   'history': [], **values}
        ContentFactoryRun.objects.filter(pk=run.pk).update(result={**run.result, 'self_heal_v1': receipt})
        run.refresh_from_db()
        return receipt

    def test_retry_backoff_one_two_five_then_completion(self):
        run = self.run_for()
        original_clock = run.updated_at
        calls = []
        def resume(**kwargs):
            self.assertFalse(connection.in_atomic_block)
            calls.append(kwargs)
            return {'status': 'queued', 'self_heal_resume': {'version': 1, 'run_id': run.run_id,
                'key': kwargs['payload']['self_heal_key'], 'intent': 'resume', 'state': 'accepted'}}
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', side_effect=resume):
            for attempt, minute in enumerate([1, 3, 8], 1):
                early = self.now if attempt == 1 else self.now + timedelta(minutes=[0, 1, 3][attempt - 1])
                run.refresh_from_db()
                decision = engine.decide(run, now=early)
                engine.apply(run, decision, now=early)
                self.assertEqual(len(calls), attempt - 1)
                run.refresh_from_db()
                due = self.now + timedelta(minutes=minute)
                decision = engine.decide(run, now=due)
                self.assertEqual(decision.at, due)
                engine.apply(run, decision, now=due)
                engine.apply(run, decision, now=due)
                self.assertEqual(len(calls), attempt)
                run.refresh_from_db()
                self.assertEqual(run.result['self_heal_v1']['attempts'], attempt)
                self.assertEqual(run.updated_at, original_clock)
        ContentFactoryRun.objects.filter(pk=run.pk).update(status='completed', result={**run.result, 'draft_ready_v1': {'body_sha256': 'a' * 64}})
        run.refresh_from_db()
        self.assertEqual(engine.decide(run, now=self.now + timedelta(minutes=9)).reason, 'delivered')

    def test_repair_and_repin_caps(self):
        run = self.run_for('EDITORIAL_REJECTED')
        self.seed(run, attempts=6)
        self.assertEqual(engine.decide(run, now=self.now).cap, 'repairable_max_attempts')
        run = self.run_for('SOURCE_CHANGED', result={'re_pin_v1': {'count': 2}})
        self.seed(run)
        self.assertEqual(engine.decide(run, now=self.now).action, 'switch_channel')

    def test_transient_and_wall_limits_are_distinct(self):
        run = self.run_for()
        self.seed(run, first_failed_at=(self.now - timedelta(hours=25)).isoformat())
        decision = engine.decide(run, now=self.now)
        self.assertEqual((decision.action, decision.cap), ('stop', 'transient_elapsed'))
        self.seed(run, first_failed_at=(self.now - timedelta(hours=49)).isoformat())
        self.assertEqual(engine.decide(run, now=self.now).cap, 'wall')

    def test_needs_owner_and_waiting_do_not_retry(self):
        for code, action in [('GITHUB_ACCESS_REQUIRED', 'await_owner'), ('HOSTED_PROXY_UNVERIFIED', 'observe')]:
            run = self.run_for(code)
            decision = engine.decide(run, now=self.now)
            self.assertEqual(decision.action, action)
            with patch.object(engine, '_execute_run') as remote:
                engine.apply(run, decision, now=self.now)
            remote.assert_not_called()

    def test_executor_off_observes_instead_of_claiming_an_attempt(self):
        run = self.run_for('SOURCE_CHANGED')
        with override_settings(ARTICLES_SOURCE_REPIN_ENABLED=False):
            self.assertEqual(engine.decide(run, now=self.now).reason, 'executor_off')
        run = self.run_for('EDITORIAL_REJECTED')
        self.seed(run, attempts=6, draft_ready=False)
        # Re-pin exhaustion always selects channel switching, so it exercises
        # the second executor independently of article delivery evidence.
        run = self.run_for('SOURCE_CHANGED', result={'re_pin_v1': {'count': 2}})
        with override_settings(ARTICLES_CHANNEL_SWITCH_ENABLED=False):
            decision = engine.decide(run, now=self.now)
            self.assertEqual((decision.action, decision.reason), ('observe', 'executor_off'))

    def test_strategy_source_and_day_caps(self):
        run = self.run_for('PUBLISHING_ADAPTER_REQUIRED', run_request={'expected_source_sha': 'a' * 40, 'strategy_pin': 'native_collection'})
        self.seed(run)
        config = self.fixture.config
        config.pillar_strategy = {**config.pillar_strategy, 'self_heal': {'version': 1,
            'day': self.now.date().isoformat(), 'strategy_attempts': 2, 'rung_attempts': {'native_collection:' + 'a' * 12: 2}}}
        config.save(update_fields=['pillar_strategy'])
        self.assertEqual(engine.decide(run, now=self.now).cap, 'strategy_rung_source')
        config.pillar_strategy['self_heal']['strategy_attempts'] = 6
        config.save(update_fields=['pillar_strategy'])
        self.assertEqual(engine.decide(run, now=self.now).cap, 'strategy_org_day')
        self.assertEqual(engine.decide(run, now=self.now + timedelta(days=1)).cap, None)

    def test_automatic_pr_fourth_refused_but_explicit_fourth_counted(self):
        for i in range(3):
            run = self.run_for(run_id=f'auto-{i}')
            self.assertTrue(engine.claim_pull_request_slot(self.org, key=f'{run.run_id}:1', now=self.now))
            self.assertTrue(engine.claim_pull_request_slot(self.org, key=f'{run.run_id}:1', now=self.now))
            self.assertEqual(engine.record_pull_request(self.org, pr_url=f'https://github.com/example/site/pull/{i}', run=run, now=self.now), i + 1)
        self.assertFalse(engine.claim_pull_request_slot(self.org, key='auto:4', now=self.now))
        self.assertEqual(engine.record_pull_request(self.org, pr_url='https://github.com/example/site/pull/founder-click', now=self.now), 4)
        self.assertEqual(engine.record_pull_request(self.org, pr_url='https://github.com/example/site/pull/founder-click', now=self.now), 4)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        alerts = list(config.pillar_strategy['ops_alerts'].values())
        self.assertEqual(len([row for row in alerts if row['alert_reason'] == 'pull_request_cap']), 1)
        self.assertTrue(engine.claim_pull_request_slot(self.org, key='tomorrow', now=self.now + timedelta(days=1)))

    @skipUnless(connection.vendor == 'postgresql', 'real row locks require PostgreSQL')
    def test_simultaneous_apply_dispatches_one_attempt(self):
        run = self.run_for()
        self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
        decision = engine.decide(run, now=self.now)
        calls = []
        # Keep strong references so garbage collection cannot hide a leaked
        # persistent worker connection before PostgreSQL test-database teardown.
        worker_connections = []
        def execute(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            calls.append(args[0].run_id)
        def worker():
            close_old_connections()
            try:
                current = ContentFactoryRun.objects.select_related('organization').get(pk=run.pk)
                worker_connections.append((connections['default'], connection.connection.info.backend_pid))
                return engine.apply(current, decision, now=self.now)
            finally:
                connections.close_all()
        with patch.object(engine, '_execute_run', side_effect=execute), ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(lambda _: worker(), range(2)))
        self.assertEqual(calls, [run.run_id])
        self.assertEqual([row['attempts'] for row in rows], [1, 1])
        worker_pids = [pid for _, pid in worker_connections]
        deadline = time.monotonic() + 1
        while True:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pid FROM pg_stat_activity WHERE pid = ANY(%s)', [worker_pids])
                remaining = cursor.fetchall()
            if not remaining or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        self.assertEqual(remaining, [], 'Finished test workers must close their own PostgreSQL sessions.')

    def test_a_run_from_before_p2_stays_as_it_is(self):
        """Every startup has P2 now, whenever it came. What stopped before that is history, nothing to repair or give back."""
        older = make_named_legacy_org('pawshare').organization
        self.assertEqual(engine.policy_mode(older), 'policy')
        before = [make_run(older, result={'error_code': 'REVIEW_PROVIDER_UNAVAILABLE'}),
                  make_run(older, stamped=True, cohort='legacy', result={'error_code': 'EDITORIAL_REJECTED'})]
        saved = list(ContentFactoryRun.objects.filter(pk__in=[run.pk for run in before]).order_by('pk').values())
        since = make_run(older, stamped=True, result={'error_code': 'REVIEW_PROVIDER_UNAVAILABLE'})
        self.assertEqual(engine._candidates(self.now, 50), [since])
        with patch.object(engine, '_execute_run') as execute, patch.object(engine, '_alert') as alert:
            self.assertEqual(engine.run_policy_sweep(now=self.now)['checked'], 1)
        execute.assert_not_called()        # The new one waits for its first minute.
        alert.assert_not_called()
        self.assertEqual(list(ContentFactoryRun.objects.filter(pk__in=[run.pk for run in before]).order_by('pk').values()), saved)

    def test_an_observed_decision_changes_nothing_and_calls_nobody(self):
        run = self.run_for()
        before = ContentFactoryRun.objects.values().get(pk=run.pk)
        with override_settings(ARTICLES_SELF_HEAL_POLICY_ENABLED=False), patch.object(engine, '_execute_run') as remote:
            receipt = engine.apply(run, engine.decide(run, now=self.now), now=self.now)
        self.assertEqual(receipt['mode'], 'observe')
        self.assertEqual(before, ContentFactoryRun.objects.values().get(pk=run.pk))
        remote.assert_not_called()

    def test_copy_ready_switch_is_once_and_preserves_original_authority_and_charge(self):
        run = self.run_for('PUBLISHING_ADAPTER_REQUIRED', run_request={'expected_source_sha': 'a' * 40, 'website_connection_id': 'original'})
        old_request, old_at = dict(run.run_request), run.updated_at
        acknowledgement = {'status': 'queued', 'channel_switch': {'version': 1, 'run_id': run.run_id,
            'key': f'{run.run_id}:copy-ready', 'state': 'applied', 'delivery_mode': 'content_only'}}
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', return_value=acknowledgement) as remote:
            first = channel_switch.switch_to_copy_ready(run=run, reason='strategy', now=self.now)
            second = channel_switch.switch_to_copy_ready(run=run, reason='strategy', now=self.now)
        self.assertEqual(first, second)
        self.assertEqual(remote.call_count, 1)
        self.assertEqual(remote.call_args.kwargs['payload']['channel_switch']['key'], f'{run.run_id}:copy-ready')
        run.refresh_from_db()
        self.assertEqual(run.run_request, old_request)
        self.assertEqual(run.updated_at, old_at)
        self.assertTrue(run.result['channel_v1']['waiting_to_publish'])

    def test_live_or_legacy_worker_without_exact_switch_ack_remains_pending(self):
        run = self.run_for('PUBLISHING_ADAPTER_REQUIRED')
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', side_effect=[
                {'status': 'pending', 'reason': 'article_worker_active'}, {'status': 'queued'}]) as remote:
            for attempt in range(2):
                receipt = channel_switch.switch_to_copy_ready(run=run, reason='strategy', now=self.now + timedelta(minutes=3*attempt))
                self.assertEqual(receipt['dispatch_state'], 'pending')
        self.assertEqual(remote.call_count, 2)

    def test_channel_switch_and_start_need_their_switch(self):
        for flag in [False, True]:
            with override_settings(ARTICLES_CHANNEL_SWITCH_ENABLED=flag):
                self.assertEqual(channel_switch.article_start_delivery_mode(organization=self.org,
                    request={'code': 'ARTICLE_SYSTEM_SETUP_REQUIRED'}), 'content_only' if flag else None)

    def test_ladder_alert_once_per_source(self):
        from types import SimpleNamespace
        connection = SimpleNamespace(verified_sha='a' * 40)
        first = channel_switch.ladder_exhausted(organization=self.org, connection=connection, fingerprint={'framework': 'nextjs'})
        second = channel_switch.ladder_exhausted(organization=self.org, connection=connection)
        self.assertEqual(first, second)
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual(len(config.pillar_strategy['ops_alerts']), 1)

    def test_uncertain_remote_effect_transfers_to_staff_without_a_second_dispatch_or_refund(self):
        from .no_delivery_refunds import refund_decision
        run = self.run_for()
        self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
        pending = {'status': 'pending', 'reconciliation_required': True, 'reason': 'policy_resume_dispatch_uncertain'}
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', return_value=pending) as remote, \
                patch.object(engine, '_alert') as alert:
            engine.apply(run, engine.decide(run, now=self.now), now=self.now)
            run.refresh_from_db()
            self.assertEqual(run.result['self_heal_v1']['pending_action']['owner'], 'staff')
            self.assertEqual(engine.decide(run, now=self.now + timedelta(hours=1)).action, 'none')
            remote.assert_called_once()
            alert.assert_called_once()
        with override_settings(ARTICLES_REGISTRY_REFUNDS_ENABLED=True):
            self.assertEqual(refund_decision(run)['why'], 'dispatch_unresolved')

    def test_old_uncertain_setup_resume_conflict_leaves_the_automatic_queue(self):
        from .no_delivery_refunds import refund_decision
        run = self.run_for('EDITORIAL_REJECTED', workflow='article_system_setup')
        earlier = self.now - timedelta(minutes=5)
        self.seed(run, attempts=1, first_failed_at=earlier.isoformat(), last_action='resume',
                  pending_action={'state': 'uncertain', 'action': 'resume', 'attempt': 1,
                                  'reason': 'repair', 'lease_until': earlier.isoformat()})
        conflict = {'content_factory_status_code': 409, 'retryable': False}
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', return_value=conflict) as remote, \
                patch.object(engine, '_alert') as alert:
            engine.apply(run, engine.decide(run, now=self.now), now=self.now)
            run.refresh_from_db()
            receipt = run.result['self_heal_v1']
            self.assertIsNone(receipt['next_at'])
            self.assertEqual(receipt['attempts'], 1)
            self.assertEqual(receipt['pending_action']['state'], 'reconciliation_required')
            self.assertEqual(receipt['pending_action']['reason'], 'policy_setup_resume_conflict')
            self.assertEqual(receipt['pending_action']['owner'], 'staff')
            self.fixture.config.refresh_from_db()
            self.assertIn(f'{run.run_id}:1', self.fixture.config.pillar_strategy['self_heal']['pull_request_slots'])
            self.assertEqual(refund_decision(run)['why'], 'dispatch_unresolved')
            later = self.now + timedelta(minutes=10)
            self.assertEqual(engine.decide(run, now=later).action, 'none')
            self.assertNotIn(run, engine._candidates(later, 50))
            remote.assert_called_once()
            alert.assert_called_once()

    def test_setup_noop_only_ends_the_attempt_with_its_exact_refusal(self):
        self.assertTrue(engine.claim_pull_request_slot(self.org, key='unrelated:1', now=self.now))
        for matching in (False, True):
            with self.subTest(matching=matching):
                run = self.run_for(workflow='article_system_setup')
                earlier = (self.now - timedelta(minutes=5)).isoformat()
                # Replaying a previously uncertain attempt can settle its own reservation.
                self.seed(run, attempts=1, first_failed_at=earlier, last_action='retry',
                          pending_action={'state': 'uncertain', 'action': 'retry', 'attempt': 1,
                                          'reason': 'backoff', 'lease_until': earlier})
                self.assertTrue(engine.claim_pull_request_slot(self.org, key=f'{run.run_id}:1', now=self.now))
                ack = {'state': 'refused', 'version': 1, 'run_id': run.run_id, 'intent': 'resume',
                       'key': f'{run.run_id}:1' if matching else 'another-key'}
                with patch('content_factory.vibe_marketing_views._call_content_factory_run_action',
                           return_value={'status': 'noop', 'resume_available': False, 'self_heal_resume': ack}) as remote:
                    decision = engine.decide(run, now=self.now)
                    engine.apply(run, decision, now=self.now)
                    engine.apply(run, decision, now=self.now)
                    remote.assert_called_once()
                self.fixture.config.refresh_from_db()
                day = self.fixture.config.pillar_strategy['self_heal']
                self.assertEqual(f'{run.run_id}:1' in day['pull_request_slots'], not matching)
                self.assertIn('unrelated:1', day['pull_request_slots'])
                self.assertEqual(day['pull_requests'], 0)
                run.refresh_from_db()
                self.assertEqual(run.result['self_heal_v1']['pending_action']['state'],
                                 'refused' if matching else 'uncertain')
                self.assertEqual(engine.decide(run, now=self.now + timedelta(minutes=3)).action,
                                 'none' if matching else 'retry')

    def declined(self, run, reason, **more):
        """Content Factory starts nothing for this attempt, and gives the same answer whenever it is sent again."""
        def answer(**sent):
            return {'status': 'noop', 'resume_available': False, 'reason': reason, **more, 'self_heal_resume': {
                'version': 1, 'run_id': run.run_id, 'key': sent['payload']['self_heal_key'], 'intent': 'resume', 'state': 'refused'}}
        return patch('content_factory.vibe_marketing_views._call_content_factory_run_action', side_effect=answer)

    def test_an_article_that_content_factory_never_resumes_stops_in_the_next_minute(self):
        for reason in sorted(engine.FINAL_REFUSALS):
            with self.subTest(reason):
                run = self.run_for('INSUFFICIENT_SOURCE_SUPPORT', workflow='direct_generate')
                self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
                with self.declined(run, reason) as remote, patch.object(engine, '_alert') as alert:
                    engine.apply(run, engine.decide(run, now=self.now), now=self.now)
                    run.refresh_from_db()
                    healing = run.result['self_heal_v1']
                    self.assertEqual((healing['pending_action']['state'], healing['last_action']), ('refused', 'resume'))
                    self.assertIn(run, engine._candidates(self.now + timedelta(minutes=1), 50))
                    engine.apply(run, engine.decide(run, now=self.now), now=self.now + timedelta(minutes=1))
                    remote.assert_called_once()
                run.refresh_from_db()
                healing = run.result['self_heal_v1']
                self.assertEqual((healing['last_action'], healing['next_at'], healing['capped']), ('stop', None, False))
                self.assertEqual([call.args[1] for call in alert.call_args_list], ['our_team_item'])
                self.assertEqual(run.result['error_code'], 'INSUFFICIENT_SOURCE_SUPPORT')
                self.assertNotIn(run, engine._candidates(self.now + timedelta(hours=1), 50))

    def test_an_attempt_that_was_sent_over_and_over_ends_with_the_answer_it_always_got(self):
        run = self.run_for('INSUFFICIENT_SOURCE_SUPPORT', workflow='direct_generate')
        hours_ago = (self.now - timedelta(hours=11)).isoformat()
        self.seed(run, attempts=1, first_failed_at=hours_ago, last_action='resume', pending_action={
            'state': 'uncertain', 'action': 'resume', 'attempt': 1, 'cap': None, 'reason': 'repair', 'claim': 'older', 'lease_until': hours_ago})
        with self.declined(run, 'research_content_shortfall_not_resumable') as remote:
            for minute in range(4):
                run.refresh_from_db()
                engine.apply(run, engine.decide(run, now=self.now + timedelta(minutes=minute)), now=self.now + timedelta(minutes=minute))
        remote.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.result['self_heal_v1']['last_action'], 'stop')

    def test_a_refusal_that_may_change_ends_only_the_attempt(self):
        """The run is at work already, or somebody else prepares it. Its next attempt has a key of its own."""
        for reason in ('precondition_recovery_already_queued', None):
            with self.subTest(reason=reason):
                run = self.run_for('INSUFFICIENT_SOURCE_SUPPORT', workflow='direct_generate')
                self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
                with self.declined(run, reason, already_queued=True) as remote:
                    engine.apply(run, engine.decide(run, now=self.now), now=self.now)
                    run.refresh_from_db()
                    self.assertEqual(run.result['self_heal_v1']['pending_action']['state'], 'declined')
                    decision = engine.decide(run, now=self.now)
                    self.assertEqual((decision.action, decision.attempt, decision.at), ('resume', 2, self.now + timedelta(minutes=2)))
                    engine.apply(run, engine.decide(run, now=decision.at), now=decision.at)
                self.assertEqual([call.kwargs['payload']['self_heal_key'] for call in remote.call_args_list],
                                 [f'{run.run_id}:1', f'{run.run_id}:2'])

    def test_a_research_ends_at_once_because_content_factory_has_no_way_to_go_on_with_one(self):
        hours_ago = (self.now - timedelta(hours=11)).isoformat()
        asked_for_hours = {'attempts': 1, 'first_failed_at': hours_ago, 'last_action': 'retry', 'pending_action': {
            'state': 'uncertain', 'action': 'retry', 'attempt': 1, 'cap': None, 'reason': 'backoff', 'claim': 'older', 'lease_until': hours_ago}}
        for workflow in sorted(engine.RESEARCHES):
            for code, saved in (('DATAFORSEO_UNAVAILABLE', {}), ('INSUFFICIENT_SOURCE_SUPPORT', {}), ('DATAFORSEO_UNAVAILABLE', asked_for_hours)):
                with self.subTest(workflow=workflow, code=code, saved=bool(saved)):
                    run = self.run_for(code, workflow=workflow)
                    self.seed(run, **{'first_failed_at': (self.now - timedelta(minutes=1)).isoformat(), **saved})
                    decision = engine.decide(run, now=self.now)
                    self.assertEqual((decision.action, decision.reason, decision.at), ('stop', 'terminal', None))
                    with patch('content_factory.vibe_marketing_views._call_content_factory_run_action') as remote, patch.object(engine, '_alert'):
                        engine.apply(run, decision, now=self.now)
                    remote.assert_not_called()
                    run.refresh_from_db()
                    self.assertEqual(run.result['self_heal_v1']['last_action'], 'stop')
                    self.assertNotIn(run, engine._candidates(self.now + timedelta(hours=1), 50))
        article = self.run_for('DATAFORSEO_UNAVAILABLE', workflow='direct_generate')
        self.seed(article, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
        self.assertEqual(engine.decide(article, now=self.now).action, 'retry')

    def test_a_refused_article_gives_its_pull_request_slot_back(self):
        self.assertTrue(engine.claim_pull_request_slot(self.org, key='unrelated:1', now=self.now))
        run = self.run_for('INSUFFICIENT_SOURCE_SUPPORT', workflow='repo_scan')
        self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
        with self.declined(run, 'failure_requires_review'):
            engine.apply(run, engine.decide(run, now=self.now), now=self.now)
        self.fixture.config.refresh_from_db()
        self.assertEqual(self.fixture.config.pillar_strategy['self_heal']['pull_request_slots'], ['unrelated:1'])

    def test_refused_setup_preserves_a_counted_pr_or_a_newer_lease_slot(self):
        for completed in (True, False):
            with self.subTest(completed=completed):
                run = self.run_for(workflow='article_system_setup')
                self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
                slot = f'{run.run_id}:1'
                pr_url = 'https://github.com/example/site/pull/1'
                def refuse(**kwargs):
                    if completed:
                        engine.record_pull_request(self.org, pr_url=pr_url, run=run, now=self.now)
                    else:
                        run.refresh_from_db()
                        run.result['self_heal_v1']['pending_action']['claim'] = 'newer-lease'
                        run.save(update_fields=['result'])
                    return {'status': 'noop', 'self_heal_resume': {'state': 'refused', 'version': 1,
                            'run_id': run.run_id, 'intent': 'resume', 'key': slot}}
                with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', side_effect=refuse):
                    engine.apply(run, engine.decide(run, now=self.now), now=self.now)
                self.fixture.config.refresh_from_db()
                day = self.fixture.config.pillar_strategy['self_heal']
                self.assertIn(slot, day['pull_request_slots'])
                self.assertEqual(slot in day['pull_request_slot_completions'], completed)
                self.assertEqual((day['pull_request_keys'], day['pull_requests']), ([pr_url], 1))
                run.refresh_from_db()
                self.assertEqual(run.result['self_heal_v1']['pending_action']['state'],
                                 'refused' if completed else 'reserved')

    def test_uncertain_resume_reuses_reserved_attempt_after_short_lease(self):
        run = self.run_for()
        self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
        replies = [{'status': 'action_pending', 'content_factory_transport_error': True}, {'status': 'queued'}]
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', side_effect=replies) as remote:
            engine.apply(run, engine.decide(run, now=self.now), now=self.now)
            run.refresh_from_db()
            engine.apply(run, engine.decide(run, now=self.now + timedelta(minutes=1)), now=self.now + timedelta(minutes=1))
            self.assertEqual(remote.call_count, 1)
            run.refresh_from_db()
            later = self.now + timedelta(minutes=2)
            engine.apply(run, engine.decide(run, now=later), now=later)
        self.assertEqual(remote.call_count, 2)
        self.assertEqual([call.kwargs['payload']['self_heal_key'] for call in remote.call_args_list], [f'{run.run_id}:1'] * 2)
        run.refresh_from_db()
        self.assertEqual(run.result['self_heal_v1']['attempts'], 1)
        self.assertEqual(len(run.result['self_heal_v1']['history']), 1)

    def test_observe_batch_of_500_organizations_has_constant_queries_and_no_changes(self):
        from organizations.models import Organization
        from django.test.utils import CaptureQueriesContext
        orgs = Organization.objects.bulk_create([Organization(domain=f'crowd-{i}.synthetic.test', name=f'Crowd {i}') for i in range(500)])
        OrganizationContentConfig.objects.bulk_create([OrganizationContentConfig(organization=org) for org in orgs])
        ContentFactoryRun.objects.bulk_create([ContentFactoryRun(run_id=f'crowd-{org.pk}', organization=org,
            status='failed', workflow='direct_generate', result={'error_code': 'REVIEW_PROVIDER_UNAVAILABLE'},
            run_request={'self_heal_policy_v1': {'version': 1, 'cohort': 'p2', 'failure_policy': 'v2'}}) for org in orgs])
        with override_settings(ARTICLES_SELF_HEAL_POLICY_ENABLED=False), \
                patch.object(engine.logger, 'info'), patch.object(engine, '_execute_run') as execute:
            start = time.perf_counter()
            with CaptureQueriesContext(connection) as queries:
                result = engine.run_policy_sweep(now=self.now, limit=500)
            elapsed = time.perf_counter() - start
        self.assertEqual(result['observed'], 500)
        self.assertLessEqual(len(queries), 3)
        self.assertLess(elapsed, 2)
        execute.assert_not_called()
        self.assertFalse(ContentFactoryRun.objects.filter(result__self_heal_v1__isnull=False).exists())

    def goal_operation(self, *, state='running'):
        from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation
        from content_factory import website_goal as goals, website_strategy as strategy
        website = WebsiteConnection.objects.create(organization=self.org, github_repo='example/site', branch='main',
            verified_sha='a' * 40, repository_id=123)
        operation = WebsiteConnectionOperation.objects.create(connection=website, generation=1, action='prepare',
            state=state, idempotency_key=f'goal:{website.pk}', payload={'company_id': str(self.fixture.company.pk)})
        goal = goals.new_goal(str(operation.pk), goals.scope_for(website, self.fixture.company.pk), now=self.now)
        goal['current_source_sha'] = website.verified_sha
        goal = strategy.set_pin(goal, 1, source=website.verified_sha, fingerprint='f' * 64, now=self.now, reason='inventory_selected')
        operation.receipt = {'goal': goal, 'reason_code': 'PUBLISHING_ADAPTER_REQUIRED', 'failure_class': 'strategy',
            'failure_occurrence_id': 'strategy-failure-one', 'failure': {'code': 'PUBLISHING_ADAPTER_REQUIRED',
                'failure_class': 'strategy', 'failure_fingerprint': 'f' * 64}}
        operation.save(update_fields=['receipt'])
        return operation

    def test_goal_policy_keeps_existing_controller_compare_and_set(self):
        from django.db import transaction
        from content_factory import website_goal_runner as runner, website_prepare as prepare
        operation = self.goal_operation()
        clock = operation.updated_at
        operation._claimed_at = clock
        operation._claimed_goal_revision = operation.receipt['goal']['revision']
        # The prepare observation changed state only in memory. The DB still
        # owns the running lease until its existing CAS commits the outcome.
        operation.state = 'needs_attention'
        with patch('content_factory.website_connections.authority_guard', side_effect=lambda *args, **kwargs: transaction.atomic()):
            runner.finish_goal(operation, now=self.now)
        self.assertEqual(operation.receipt['self_heal_v1']['attempts'], 1)
        self.assertEqual(operation.receipt['goal']['strategy_pin']['rung'], 'deterministic')
        saved = type(operation).objects.get(pk=operation.pk)
        self.assertEqual((saved.state, saved.updated_at), ('running', clock))
        self.assertIs(prepare._persist_prepare_claim(operation, now=self.now + timedelta(seconds=1)), operation)
        saved.refresh_from_db()
        self.assertEqual(saved.state, 'pending')
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual(config.pillar_strategy['self_heal']['strategy_attempts'], 1)
        replay = {**saved.receipt, '_organization': self.org, '_operation': saved, 'run_request': saved.payload}
        self.assertEqual(engine.decide(replay, now=self.now + timedelta(seconds=2)).action, 'none')

    def test_goal_switch_has_no_channel_ask_and_one_ladder_alert(self):
        from content_factory.website_goal_runner import wait_for_channel
        operation = self.goal_operation()
        wait_for_channel(operation, operation.receipt['goal'])
        wait_for_channel(operation, operation.receipt['goal'])
        self.assertIsNone(operation.receipt['user_action'])
        self.assertNotIn('choose_article_channel', json.dumps(operation.receipt))
        config = OrganizationContentConfig.objects.get(organization=self.org)
        self.assertEqual(len(config.pillar_strategy['ops_alerts']), 1)

    def test_strategy_exhaustion_keeps_the_repository_ladder(self):
        from content_factory import website_strategy as strategy
        operation = self.goal_operation()
        next_goal = strategy.advance(operation.receipt['goal'], source='a' * 40, now=self.now,
            reason='strategy_exhausted', organization=self.org)
        self.assertEqual(next_goal['strategy_pin']['rung'], 'deterministic')

    def test_publish_only_recovery_cannot_enter_generic_article_orchestration(self):
        from content_factory.self_heal_testing import fake_provider
        run = self.run_for(result={'publish_reviewed_v1': {'source_run_id': 'saved-source'},
            'article_approval_v1': {'source': 'publish_reviewed', 'approved_body_sha256': 'a' * 64}})
        self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
        specialized = []
        with fake_provider('content_factory.publish_reviewed_draft', retry_publish=lambda value: specialized.append(value.run_id) or {'status': 'queued'}), \
                patch('content_factory.vibe_marketing_views._call_content_factory_run_action') as generic:
            engine.apply(run, engine.decide(run, now=self.now), now=self.now)
        self.assertEqual(specialized, [run.run_id])
        generic.assert_not_called()


class LockedPolicyMetadataTests(TransactionTestCase):
    """Metadata preserves fresh callback fields without repeated row locking."""

    def test_fresh_owner_check_reads_locked_authority_without_unrelated_request_payload(self):
        from django.test.utils import CaptureQueriesContext
        fixture = make_p2_org()
        run = make_run(fixture.organization, result={})
        ContentFactoryRun.objects.filter(pk=run.pk).update(result={'run_owner_v1': {
            'schema_version': 1, 'identity': {}, 'authority': {'event_protocol': 1}}})
        field = ContentFactoryRun._meta.get_field('run_request')
        with patch.object(field, 'from_db_value', side_effect=AssertionError('Unrelated request payload was loaded')):
            with CaptureQueriesContext(connection) as queries:
                self.assertTrue(engine._fresh_owned_run(run))
        selects = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith('SELECT')]
        self.assertEqual(len(selects), 1)
        if connection.features.has_select_for_update:
            self.assertIn('FOR UPDATE', selects[0])

    def test_existing_config_uses_two_fresh_locked_reads_in_org_then_config_order(self):
        from django.db import transaction
        from django.test.utils import CaptureQueriesContext
        fixture = make_p2_org()
        OrganizationContentConfig.objects.filter(pk=fixture.config.pk).update(
            pillar_strategy={"fresh_policy": {"kept": True}})
        with transaction.atomic():
            with CaptureQueriesContext(connection) as queries:
                current = engine._locked_config(fixture.organization)
        self.assertEqual(current.pk, fixture.config.pk)
        self.assertEqual(current.pillar_strategy, {"fresh_policy": {"kept": True}})
        self.assertEqual(len(queries), 2)
        self.assertIn(connection.ops.quote_name(fixture.organization._meta.db_table), queries[0]["sql"])
        self.assertIn(connection.ops.quote_name(OrganizationContentConfig._meta.db_table), queries[1]["sql"])
        if connection.features.has_select_for_update:
            self.assertTrue(all("FOR UPDATE" in query["sql"] for query in queries))

    def test_missing_config_is_created_and_reloaded_under_the_same_org_lock(self):
        from django.db import transaction
        from django.test.utils import CaptureQueriesContext
        from organizations.models import Organization
        organization = Organization.objects.create(name="Synthetic missing config", domain="missing-config.synthetic.test")
        self.assertFalse(OrganizationContentConfig.objects.filter(organization=organization).exists())
        with transaction.atomic():
            with CaptureQueriesContext(connection) as queries:
                current = engine._locked_config(organization)
        self.assertEqual(current.organization_id, organization.pk)
        self.assertEqual(OrganizationContentConfig.objects.filter(organization=organization).count(), 1)
        self.assertIn(connection.ops.quote_name(Organization._meta.db_table), queries[0]["sql"])
        self.assertIn(connection.ops.quote_name(OrganizationContentConfig._meta.db_table), queries[-1]["sql"])
        if connection.features.has_select_for_update:
            self.assertIn("FOR UPDATE", queries[0]["sql"])
            self.assertIn("FOR UPDATE", queries[-1]["sql"])

    def test_locked_metadata_uses_one_update_and_preserves_worker_clock_and_fields(self):
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext
        fixture = make_p2_org()
        run = make_run(fixture.organization, result={"callback": {"kept": True}})
        clock = run.updated_at
        with transaction.atomic():
            current = ContentFactoryRun.objects.select_for_update().get(pk=run.pk)
            with CaptureQueriesContext(connection) as queries:
                engine._write_locked_run(current, {"attempts": 1})
        self.assertEqual(len(queries), 1)
        self.assertTrue(queries[0]["sql"].lstrip().upper().startswith("UPDATE"))
        run.refresh_from_db()
        self.assertEqual(run.result, {"callback": {"kept": True}, "self_heal_v1": {"attempts": 1}})
        self.assertEqual(run.updated_at, clock)

    def test_locked_writer_refuses_without_a_transaction(self):
        fixture = make_p2_org()
        run = make_run(fixture.organization)
        with self.assertRaisesRegex(RuntimeError, "current Run row lock"):
            engine._write_locked_run(run, {"attempts": 1})
