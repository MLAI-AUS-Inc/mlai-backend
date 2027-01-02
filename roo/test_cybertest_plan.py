"""Execution snapshots contain bounded metadata, never repository source."""
import copy
import unittest
import json
from pathlib import Path
from roo import cybertest_delivery as delivery
from roo.cybertest_policy import CheckoutError
from roo.test_cybertest_delivery import basic


def plan():
    contract = delivery.purchase_contract({**basic(), 'commitSha': 'c'*40, 'sourceManifestSha256': 'd'*64})
    return {'algorithm': 'basic-source-v1', 'contract': contract, 'commitSha': contract['commitSha'],
            'sourceManifestSha256': contract['sourceManifestSha256'], 'scope': ['get-client-referrals'],
            'route': 'supabase', 'model': 'kimi-k3', 'pricing': {'input': 3, 'cachedInput': .3, 'output': 15},
            'contextSha256': 'a'*64,
            'execution': {'maxSourceBytes': 1000000, 'maxFiles': 100, 'maxSourceBatches': 10,
                          'maxDurationMs': 60000, 'maxModelUsd': 5, 'reportReserveUsd': 1},
            'workload': {'files': 1, 'sourceBytes': 10, 'sourceBatches': 1, 'inputTokenUpperBound': 100,
                         'outputTokenLimit': 16384, 'sourceReserveUsd': .3},
            'checks': contract['checks'], 'batchRanges': [[{'file': 'functions/hello/index.ts', 'start': 0, 'end': 10}]]}


class ExecutionPlanTests(unittest.TestCase):
    def test_customer_scope_contains_the_purchased_checks_but_not_internal_execution_settings(self):
        from roo import cybertest_plan
        value = json.loads((Path(__file__).parent/'fixtures/upgrade-execution-plan-v1.json').read_text())
        public = cybertest_plan.public_purchase_scope({**value['contract'], 'executionPlan': value})
        self.assertEqual(public['runtime_targets'], ['hello'])
        self.assertEqual(public['source_checks'], [
            {'kind': c['kind'], 'files': c['files']} for c in value['sourceChecks']])
        self.assertEqual(public['commit_sha'], value['commitSha'])
        self.assertEqual(public['phase'], 'upgrade')
        self.assertEqual(public['total_points'], 48)
        self.assertEqual(public['due_points'], 24)
        self.assertNotIn('policy', public)
        self.assertNotIn('pricing', public)
        self.assertNotIn('model', public)
        self.assertEqual(cybertest_plan.public_purchase_scope({}), None)

    def test_actual_upgrade_plan_roundtrips_and_rejects_undeclared_or_unbounded_work(self):
        from roo.cybertest_plan import execution_plan
        value = json.loads((Path(__file__).parent/'fixtures/upgrade-execution-plan-v1.json').read_text())
        self.assertEqual(execution_plan(value, value['contract']), value)
        for mutate in [lambda p: p['runtimeTargets'].append(p['runtimeTargets'][0]),
                       lambda p: p['runtimeTargets'][0].update(name='../outside'),
                       lambda p: p['sourceChecks'][0].update(files=['../outside']),
                       lambda p: p['sourceChecks'][0].update(rawSource='source'),
                       lambda p: p['sourceChecks'][0].update(checkId='undeclared'),
                       lambda p: p['sourceChecks'][0].update(kind='source_batch'),
                       lambda p: p['execution'].update(maxParallelRuntime=3),
                       lambda p: p['workload'].update(requestReserveUsd=1000),
                       lambda p: p['workload'].update(runtimeTargets=2),
                       lambda p: p.update(baseReportSha256='invalid'),
                       lambda p: p.update(parentAuditId='invalid'),
                       lambda p: p.update(coverage=[{'raw': 'secret'}]),
                       lambda p: p['policy']['large'].update(maxDurationMs=0)]:
            changed = copy.deepcopy(value)
            mutate(changed)
            with self.subTest(changed=changed), self.assertRaises(CheckoutError):
                execution_plan(changed, value['contract'])

    def test_actual_node_plan_is_accepted_without_source_or_field_loss(self):
        from roo.cybertest_plan import execution_plan
        for version in ('v1', 'v2'):
            value = json.loads((Path(__file__).parent / f'fixtures/basic-execution-plan-{version}.json').read_text())
            with self.subTest(version=version):
                self.assertEqual(execution_plan(value, value['contract']), value)

    def test_v2_requires_one_source_free_backend_answer_and_v1_retains_its_contract(self):
        from roo.cybertest_plan import execution_plan
        import hashlib
        original = json.loads((Path(__file__).parent / 'fixtures/basic-execution-plan-v1.json').read_text())
        ids = set()
        for answer in ('yes', 'no', 'unsure'):
            value = {**original, 'algorithm': 'basic-source-v2', 'backendAnswer': answer}
            basis = {k: v for k, v in value.items() if k != 'contract'}
            digest = hashlib.sha256(json.dumps(basis, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
            value['contract'] = {**original['contract'], 'planId': digest}
            ids.add(digest)
            self.assertEqual(execution_plan(value, value['contract']), value)
        self.assertEqual(len(ids), 3)
        for change in ({'algorithm': 'basic-source-v2'}, {'algorithm': 'basic-source-v3'},
                       {'algorithm': 'basic-source-v2', 'backendAnswer': 'yes', 'continuesAlone': True},
                       {'backendAnswer': 'yes'}, {'algorithm': 'basic-source-v2', 'backendAnswer': True},
                       {'algorithm': 'basic-source-v2', 'backendAnswer': 'some free text'}):
            with self.subTest(change=change), self.assertRaises(CheckoutError):
                execution_plan({**original, **change}, original['contract'])
        self.assertEqual(execution_plan(original, original['contract']), original)

    def test_v3_also_says_whether_the_check_may_carry_on_alone(self):
        from roo.cybertest_plan import execution_plan
        for alone in (True, False):
            value = {**plan(), 'algorithm': 'basic-source-v3', 'backendAnswer': 'no', 'continuesAlone': alone}
            self.assertEqual(execution_plan(value, value['contract']), value)
        for change in ({'continuesAlone': None}, {'continuesAlone': 'yes'}, {'continuesAlone': 1},
                       {'backendAnswer': None}, {'algorithm': 'basic-source-v4'}, {'algorithm': ['basic-source-v3']},
                       {'algorithm': 'incremental-upgrade-v1'}, {'readsMore': True}):
            with self.subTest(change=change), self.assertRaises(CheckoutError):
                execution_plan({**value, **change}, value['contract'])

    def normalize(self, value):
        from roo import cybertest_plan
        return cybertest_plan.execution_plan(value, plan()['contract'])

    def test_bounded_snapshot_roundtrips_and_is_copied(self):
        value = plan()
        actual = self.normalize(value)
        self.assertEqual(actual, value)
        actual['execution']['maxFiles'] = 1
        self.assertEqual(value['execution']['maxFiles'], 100)

    def test_rejects_raw_source_changed_contract_and_unbounded_metadata(self):
        for mutate in [lambda v: v.update(rawSource='secret'),
                       lambda v: v['batchRanges'][0][0].update(content='source'),
                       lambda v: v['batchRanges'][0][0].update(file='../outside'),
                       lambda v: v['contract'].update(planId='f'*64),
                       lambda v: v.update(checks=[None]),
                       lambda v: v['execution'].update(maxDurationMs=0),
                       lambda v: v['execution'].update(reportReserveUsd=5),
                       lambda v: v['workload'].update(sourceBatches=2),
                       lambda v: v['execution'].update(maxModelUsd=10**1000),
                       lambda v: v.update(scope=['different'])]:
            value = copy.deepcopy(plan())
            mutate(value)
            # Scope is bound by the quote selection, not by this metadata validator.
            if value['scope'] == ['different']:
                self.assertEqual(self.normalize(value)['scope'], ['different'])
            else:
                with self.assertRaises(CheckoutError):
                    self.normalize(value)
