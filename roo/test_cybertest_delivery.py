"""Pure billing policy tests: no Django setup, database or provider calls."""
import unittest
import json
from pathlib import Path
try:
    from roo.cybertest_delivery import phase_price, assess_delivery, delivery_settlement
except ModuleNotFoundError:
    phase_price = assess_delivery = delivery_settlement = None

AUDIT = '00000000-0000-4000-8000-000000000001'
PARENT = '00000000-0000-4000-8000-000000000002'
PRICING = {'usd_per_aud': '0.5', 'aud_per_point': '2'}

def basic():
    return {'version': 1, 'phase': 'basic', 'tier': 'basic', 'planId': 'a'*64, 'checks': [
        {'id': 'basic:source:1', 'kind': 'source_batch', 'required': True},
        {'id': 'basic:credentials', 'kind': 'credential_patterns', 'required': True},
        {'id': 'basic:review', 'kind': 'evidence_review', 'required': False},
    ]}

def evidence():
    return {'auditId': AUDIT, 'planId': 'a'*64, 'checks': [
        {'id': 'basic:source:1', 'status': 'completed'},
        {'id': 'basic:credentials', 'status': 'completed'},
        {'id': 'basic:review', 'status': 'completed'},
    ], 'report': {'persisted': True, 'sha256': 'b'*64}}

def usage(cost=2):
    return {'auditId': AUDIT, 'status': 'complete', 'pendingCalls': 0,
            'unpricedCalls': 0, 'storageFailed': False, 'modelCostUsd': cost}

def upgrade(tier='standard'):
    return {'version': 1, 'phase': 'upgrade', 'tier': tier, 'parentCheckoutId': PARENT,
            'planId': 'a'*64, 'checks': [
                {'id': 'upgrade:target:referrals', 'kind': 'runtime_target', 'required': True},
                {'id': 'upgrade:review', 'kind': 'evidence_review', 'required': False}]}

class DeliveryPolicyTests(unittest.TestCase):
    def test_basic_cannot_omit_source_or_credentials_or_make_them_optional(self):
        original = basic()['checks']
        variants = [[c for c in original if c['kind'] != kind] for kind in ('source_batch', 'credential_patterns')]
        variants += [[{**c, 'required': False} if c['kind'] == kind else c for c in original] for kind in ('source_batch', 'credential_patterns')]
        for checks in variants:
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                assess_delivery({**basic(), 'checks': checks}, {**evidence(), 'checks': [{'id': c['id'], 'status': 'completed'} for c in checks]}, AUDIT)

    def test_shared_wire_fixture_preserves_delivered_partial_contract(self):
        fixture = json.loads((Path(__file__).parent/'fixtures'/'phase-contract-v1.json').read_text())
        result = assess_delivery(fixture['contract'], fixture['evidence'], fixture['evidence']['auditId'])
        digest = result.pop('evidenceSha256')
        self.assertEqual(result, fixture['expected'])
        self.assertRegex(digest, r'^[a-f0-9]{64}$')

    def test_basic_price_follows_the_number_of_source_batches(self):
        def sized(batches):
            checks = [{'id': f'basic:source:{i+1}', 'kind': 'source_batch', 'required': True} for i in range(batches)]
            return {**basic(), 'checks': checks + basic()['checks'][1:]}
        for batches, points in [(1, 10), (64, 10), (65, 20), (128, 20), (129, 30), (910, 150)]:
            with self.subTest(batches=batches):
                self.assertEqual(phase_price(sized(batches)), {'totalPoints': points, 'duePoints': points})

    def test_phase_prices_are_incremental(self):
        self.assertTrue(callable(phase_price), 'phase policy is not implemented')
        self.assertEqual(phase_price(basic()), {'totalPoints': 10, 'duePoints': 10})
        self.assertEqual(phase_price(upgrade()), {'totalPoints': 48, 'duePoints': 24})
        self.assertEqual(phase_price(upgrade('large')), {'totalPoints': 124, 'duePoints': 100})
        for change in [{'parentCheckoutId': None}, {'tier': 'enterprise'}, {'version': True}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                phase_price({**upgrade(), **change})

    def test_zero_findings_and_optional_errors_do_not_force_model_only_settlement(self):
        value = evidence()
        value['checks'][2]['status'] = 'error'
        result = delivery_settlement(basic(), value, AUDIT, PRICING, None)
        self.assertEqual(result['delivery']['status'], 'partial')
        self.assertTrue(result['delivery']['minimumMet'])
        self.assertEqual(result['charge_microroo'], 10_000_000)
        self.assertEqual(result['refund_microroo'], 0)

    def test_missing_required_basic_work_retains_only_actual_model_cost_capped_at_the_price(self):
        value = evidence(); value['checks'][0]['status'] = 'incomplete'
        result = delivery_settlement(basic(), value, AUDIT, PRICING, usage(2))
        self.assertEqual(result['charge_microroo'], 2_000_000)
        self.assertEqual(result['refund_microroo'], 8_000_000)
        capped = delivery_settlement(basic(), value, AUDIT, PRICING, usage(99))
        self.assertEqual(capped['charge_microroo'], 10_000_000)

    def test_failed_upgrade_refunds_whole_difference_even_if_costs_are_unknown(self):
        value = {**evidence(), 'checks': [{'id': 'upgrade:target:referrals', 'status': 'error'}]}
        for tier, refund in [('standard', 24_000_000), ('large', 100_000_000)]:
            result = delivery_settlement(upgrade(tier), value, AUDIT, {}, None)
            self.assertEqual(result['charge_microroo'], 0)
            self.assertEqual(result['refund_microroo'], refund)
            self.assertEqual(result['basis'], 'upgrade_not_delivered')

    def test_unknown_or_other_audit_usage_cannot_settle_a_failed_basic(self):
        value = evidence(); value['report'] = {'persisted': False}
        for costs in [None, {**usage(), 'pendingCalls': 1}, {**usage(), 'auditId': PARENT}]:
            with self.subTest(costs=costs), self.assertRaises(ValueError):
                delivery_settlement(basic(), value, AUDIT, PRICING, costs)

    def test_interrupted_sponsored_basic_settles_without_provider_usage(self):
        value = {**evidence(), 'checks': [], 'report': {'persisted': False}}
        pricing = {**PRICING, 'sponsored': True}
        settled = delivery_settlement(basic(), value, AUDIT, pricing, None)
        self.assertEqual(settled['basis'], 'sponsored_not_delivered')
        self.assertEqual(settled['charge_microroo'], 0)
        self.assertEqual(settled['refund_microroo'], 0)
        self.assertFalse(settled['delivery']['minimumMet'])
        self.assertNotIn('model_cost_usd', settled)
        self.assertEqual(delivery_settlement(basic(), value, AUDIT, pricing, usage(), existing=settled), settled)
        legacy = delivery_settlement(basic(), value, AUDIT, PRICING, usage())
        self.assertEqual(delivery_settlement(basic(), value, AUDIT, pricing, usage(), existing=legacy), legacy)
        with self.assertRaises(ValueError):
            delivery_settlement(basic(), {**value, 'auditId': PARENT}, AUDIT, pricing, None)

    def test_settlement_replay_is_idempotent_and_changed_evidence_is_rejected(self):
        result = delivery_settlement(basic(), evidence(), AUDIT, PRICING, None)
        existing = {**result, 'retained_ledger_id': 'ledger-reference'}
        self.assertEqual(delivery_settlement(basic(), evidence(), AUDIT, PRICING, None, existing=existing), existing)
        value = evidence(); value['report']['sha256'] = 'c'*64
        with self.assertRaises(ValueError):
            delivery_settlement(basic(), value, AUDIT, PRICING, None, existing=existing)

    def test_foreign_duplicate_and_stale_check_evidence_is_rejected(self):
        for change in [{'auditId': PARENT}, {'planId': 'c'*64},
                       {'checks': evidence()['checks']*2},
                       {'checks': [{'id': 'unknown', 'status': 'completed'}]},
                       {'report': {'persisted': True, 'sha256': ''}}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                assess_delivery(basic(), {**evidence(), **change}, AUDIT)

    def test_empty_or_optional_only_plans_cannot_deliver(self):
        for checks in [[], [{'id': 'basic:report', 'kind': 'report', 'required': True}],
                       [{'id': 'basic:review', 'kind': 'evidence_review', 'required': False}],
                       basic()['checks']*2]:
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                assess_delivery({**basic(), 'checks': checks}, evidence(), AUDIT)

    def test_canonical_evidence_ignores_input_order_not_changed_coverage(self):
        plan, value = basic(), evidence()
        expected = assess_delivery(plan, value, AUDIT)['evidenceSha256']
        plan['checks'].reverse(); value['checks'].reverse()
        self.assertEqual(assess_delivery(plan, value, AUDIT)['evidenceSha256'], expected)
        value['checks'][0]['status'] = 'error'
        self.assertNotEqual(assess_delivery(plan, value, AUDIT)['evidenceSha256'], expected)

    def test_purchased_plan_is_bound_to_consent_and_rejects_changed_commit(self):
        from roo.cybertest_policy import binding, binding_digest
        purchase = {**basic(), 'commitSha': 'c'*40, 'sourceManifestSha256': 'd'*64}
        intent = {'github_actor_id': '123', 'repository_id': '456', 'workspace_id': PARENT,
                  'repository': 'fixture/project', 'scope': 'all', 'mlai_user_id': '9',
                  'mlai_company_id': AUDIT, 'purchase': purchase}
        self.assertIn('purchase', binding(intent))
        self.assertNotEqual(binding_digest(intent), binding_digest({**intent, 'purchase': {**purchase, 'commitSha': 'e'*40}}))
        self.assertNotEqual(binding_digest(intent), binding_digest({**intent, 'purchase': {**purchase, 'planId': 'f'*64}}))
        for change in [{'commitSha': 'main'}, {'sourceManifestSha256': None}, {'checks': []}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                binding({**intent, 'purchase': {**purchase, **change}})

def no_double_check(status='error'):
    """Every required part was read and saved, but the double-check never finished."""
    value = evidence()
    value['checks'][2]['status'] = status
    return value


class DoubleCheckChargeTests(unittest.TestCase):
    """A paid basic check without its double-check costs the AI cost only."""
    def settle(self, value, costs=None, *, contract=None, pricing=PRICING, on=True, **options):
        return delivery_settlement(contract or basic(), value, AUDIT, pricing, costs,
                                   charge_needs_double_check=on, **options)

    def test_a_missing_double_check_costs_only_the_ai_cost(self):
        for status in ('error', 'incomplete', 'skipped'):
            with self.subTest(status=status):
                result = self.settle(no_double_check(status), usage(2))
                self.assertEqual(result['basis'], 'double_check_not_delivered')
                self.assertEqual((result['charge_microroo'], result['refund_microroo']), (2_000_000, 8_000_000))
                self.assertTrue(result['delivery']['minimumMet'])
        unseen = no_double_check()
        del unseen['checks'][2]
        self.assertEqual(self.settle(unseen, usage(2))['basis'], 'double_check_not_delivered')

    def test_the_charge_uses_the_price_on_the_receipt_and_never_passes_it(self):
        half = self.settle(no_double_check(), usage(2), points=20)
        self.assertEqual((half['charge_microroo'], half['refund_microroo']), (2_000_000, 18_000_000))
        capped = self.settle(no_double_check(), usage(99), points=20)
        self.assertEqual((capped['charge_microroo'], capped['refund_microroo']), (20_000_000, 0))
        self.assertEqual(capped['basis'], 'double_check_not_delivered')

    def test_calls_without_a_price_do_not_hold_the_points(self):
        costs = {**usage(None), 'status': 'incomplete', 'unpricedCalls': 2, 'knownModelCostUsd': 2}
        self.assertEqual(self.settle(no_double_check(), costs)['charge_microroo'], 2_000_000)
        for change in [{'pendingCalls': 1}, {'storageFailed': True}, {'auditId': PARENT}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.settle(no_double_check(), {**costs, **change})
        with self.assertRaises(ValueError):
            self.settle(no_double_check(), None)

    def test_a_finished_double_check_still_costs_the_full_price(self):
        result = self.settle(evidence())
        self.assertEqual((result['basis'], result['charge_microroo']), ('phase_delivered', 10_000_000))
        plan = {**basic(), 'checks': basic()['checks'][:2]}
        without = {**evidence(), 'checks': evidence()['checks'][:2]}
        self.assertEqual(self.settle(without, contract=plan)['basis'], 'phase_delivered')

    def test_free_checks_and_deeper_checks_keep_their_rule(self):
        free = self.settle(no_double_check(), pricing={**PRICING, 'sponsored': True})
        self.assertEqual(free['basis'], 'phase_delivered')
        value = {**evidence(), 'checks': [{'id': 'upgrade:target:referrals', 'status': 'completed'},
                                          {'id': 'upgrade:review', 'status': 'error'}]}
        self.assertEqual(self.settle(value, contract=upgrade())['basis'], 'phase_delivered')

    def test_missing_required_work_keeps_its_own_basis(self):
        value = no_double_check(); value['checks'][0]['status'] = 'incomplete'
        self.assertEqual(self.settle(value, usage(2))['basis'], 'model_usage_only')

    def test_a_settled_check_keeps_the_rule_it_was_settled_under(self):
        before = self.settle(no_double_check(), on=False)
        self.assertEqual((before['basis'], before['charge_microroo']), ('phase_delivered', 10_000_000))
        self.assertEqual(self.settle(no_double_check(), usage(2), existing=before), before)
        after = self.settle(no_double_check(), usage(2))
        self.assertEqual(self.settle(no_double_check(), usage(2), on=False, existing=after), after)
        for value, costs in [(evidence(), usage(2)), (no_double_check(), usage(3))]:
            with self.assertRaises(ValueError):
                self.settle(value, costs, existing=after)


if __name__ == '__main__':
    unittest.main()
