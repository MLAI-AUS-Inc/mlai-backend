"""When a stopped article is tried again, how often, and what is never sent twice."""
from django.db import connections
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import time
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from content_factory import failure_policy_engine as engine
from content_factory.self_heal_testing import ALL_FLAGS_ON, make_p2_org, make_run, make_named_legacy_org
from content_factory.models import OrganizationContentConfig
from workflow_runs.models import ContentFactoryRun

# An article that MLAI Chat keeps. An article run without the mark is from the older setup, and history.
KEPT = {'saved_article': True}


@override_settings(**ALL_FLAGS_ON)
class PolicyTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.fixture = make_p2_org()
        self.org = self.fixture.organization
        self.now = timezone.now()

    def run_for(self, code='REVIEW_PROVIDER_UNAVAILABLE', **kwargs):
        result = {'error_code': code, **kwargs.pop('result', {})}
        return make_run(self.org, stamped=True, result=result, **{'run_request': KEPT, **kwargs})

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

    def test_an_article_is_repaired_six_times_at_most(self):
        run = self.run_for('EDITORIAL_REJECTED')
        self.seed(run, attempts=5)
        self.assertEqual(engine.decide(run, now=self.now).action, 'resume')
        self.seed(run, attempts=6)
        decision = engine.decide(run, now=self.now)
        self.assertEqual((decision.action, decision.cap), ('stop', 'repairable_max_attempts'))

    def test_what_would_change_a_website_another_way_is_no_way_on_for_an_article(self):
        for code in ('SOURCE_CHANGED', 'PUBLISHING_ADAPTER_REQUIRED'):
            with self.subTest(code):
                decision = engine.decide(self.run_for(code), now=self.now)
                self.assertEqual((decision.action, decision.at, decision.reason, decision.cap), ('stop', None, 'terminal', None))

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
        before = [make_run(older, run_request=KEPT, result={'error_code': 'REVIEW_PROVIDER_UNAVAILABLE'}),
                  make_run(older, run_request=KEPT, stamped=True, cohort='legacy', result={'error_code': 'EDITORIAL_REJECTED'}),
                  # One that was to be written for a website.
                  make_run(older, stamped=True, result={'error_code': 'REVIEW_PROVIDER_UNAVAILABLE'})]
        saved = list(ContentFactoryRun.objects.filter(pk__in=[run.pk for run in before]).order_by('pk').values())
        since = make_run(older, run_request=KEPT, stamped=True, result={'error_code': 'REVIEW_PROVIDER_UNAVAILABLE'})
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

    def test_uncertain_remote_effect_transfers_to_staff_without_a_second_dispatch(self):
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

    def test_only_the_exact_refusal_of_this_attempt_ends_it(self):
        earlier = (self.now - timedelta(minutes=5)).isoformat()
        for exact, state, attempt in ((True, 'declined', 2), (False, 'uncertain', 1)):
            with self.subTest(exact=exact):
                run = self.run_for()
                # Sent before, and nobody knows what became of it.
                self.seed(run, attempts=1, first_failed_at=earlier, last_action='retry', pending_action={
                    'state': 'uncertain', 'action': 'retry', 'attempt': 1, 'reason': 'backoff', 'lease_until': earlier})
                answer = {'state': 'refused', 'version': 1, 'run_id': run.run_id, 'intent': 'resume',
                          'key': f'{run.run_id}:1' if exact else 'another-key'}
                with patch('content_factory.vibe_marketing_views._call_content_factory_run_action',
                           return_value={'status': 'noop', 'resume_available': False, 'self_heal_resume': answer}) as remote:
                    decision = engine.decide(run, now=self.now)
                    engine.apply(run, decision, now=self.now)
                    engine.apply(run, decision, now=self.now)
                    remote.assert_called_once()
                run.refresh_from_db()
                self.assertEqual(run.result['self_heal_v1']['pending_action']['state'], state)
                following = engine.decide(run, now=self.now + timedelta(minutes=3))
                self.assertEqual((following.action, following.attempt), ('retry', attempt))

    def test_a_late_answer_leaves_a_newer_lease_alone(self):
        run = self.run_for()
        self.seed(run, first_failed_at=(self.now - timedelta(minutes=1)).isoformat())
        def refuse(**sent):
            run.refresh_from_db()
            run.result['self_heal_v1']['pending_action']['claim'] = 'newer-lease'
            run.save(update_fields=['result'])
            return {'status': 'noop', 'self_heal_resume': {'state': 'refused', 'version': 1, 'run_id': run.run_id,
                                                           'intent': 'resume', 'key': sent['payload']['self_heal_key']}}
        with patch('content_factory.vibe_marketing_views._call_content_factory_run_action', side_effect=refuse):
            engine.apply(run, engine.decide(run, now=self.now), now=self.now)
        run.refresh_from_db()
        pending = run.result['self_heal_v1']['pending_action']
        self.assertEqual((pending['state'], pending['claim']), ('reserved', 'newer-lease'))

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
                    run = self.run_for(code, workflow=workflow, run_request={})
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

    def test_looking_at_500_startups_takes_one_look_per_article_and_changes_nothing(self):
        from organizations.models import Organization
        from django.test.utils import CaptureQueriesContext
        orgs = Organization.objects.bulk_create([Organization(domain=f'crowd-{i}.synthetic.test', name=f'Crowd {i}') for i in range(500)])
        OrganizationContentConfig.objects.bulk_create([OrganizationContentConfig(organization=org) for org in orgs])
        ContentFactoryRun.objects.bulk_create([ContentFactoryRun(run_id=f'crowd-{org.pk}', organization=org,
            status='failed', workflow='direct_generate', result={'error_code': 'REVIEW_PROVIDER_UNAVAILABLE'},
            run_request={**KEPT, 'self_heal_policy_v1': {'version': 1, 'cohort': 'p2', 'failure_policy': 'v2'}}) for org in orgs])
        with override_settings(ARTICLES_SELF_HEAL_POLICY_ENABLED=False), \
                patch.object(engine.logger, 'info'), patch.object(engine, '_execute_run') as execute:
            start = time.perf_counter()
            with CaptureQueriesContext(connection) as queries:
                result = engine.run_policy_sweep(now=self.now, limit=500)
            elapsed = time.perf_counter() - start
        self.assertEqual(result['observed'], 500)
        # The batch itself, and for each article whether its draft was kept meanwhile.
        self.assertLessEqual(len(queries), 3 + 500)
        self.assertLess(elapsed, 2)
        execute.assert_not_called()
        self.assertFalse(ContentFactoryRun.objects.filter(result__self_heal_v1__isnull=False).exists())


class LockedPolicyMetadataTests(TransactionTestCase):
    """Metadata preserves fresh callback fields without repeated row locking."""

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
