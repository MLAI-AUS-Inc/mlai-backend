"""P2.1 backend registry (be-registry): the vendored bytes, both views, and the policy reads.

Covers the contract's be-registry acceptance lines for the registry-hash test,
L4 (the IF-P2-03 equivalence tests), the canonical action ids, the registry half
of "an unknown code is Working on it", and the checker's IF-P2-01 and IF-P2-27
checks.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from . import registry_policy
from . import website_failure_contract as contract
from .self_heal_testing import ALL_FLAGS_ON, make_p2_org

ROOT = Path(__file__).resolve().parents[1]
# cf-registry's bytes, checked with cmp when vendored. Merge provenance is checked remotely.
# Registry/envelope bytes: adds the SDK and sandbox fault codes (A5) and puts the
# editorial currency codes on existing policies (B9), adds
# the B10 codes and RUN_BUDGET_NOT_CONFIGURED (B14),
# the research rows (B16 research_scope_invalid, B23 add_seed_topics), and
# PROFILE_DRAFT_UNAVAILABLE back on its pre-P2 stop in both views (E12) ahead of
# the CF pin bump, the four deployment_* stops on "fixing" copy (F4 rule 3), and
# plain founder messages for all 362 codes (F2, CF #1343).
VENDORED_SHA256 = {
    "contracts/failure-codes.json": "841b9acdb33ef53ada9b202784d4134c9e4f5302ae9da6e39fb30357ddc714de",
    "contracts/failure-envelope-v1.schema.json": "84fa89a755853a41e67df56b219639a32ef8ab5c09c6adc6df9bb187bd108bd2",
    "contracts/setup-delivery-v1.schema.json": "6a604e610716ba45c6c1e8491daae94cc51ece99e8e3d6c693ac378674581069",
    "content_factory/failure_registry_pre_p2.json": "b13710a9e61383e259226187c6a8b1a23af1b922d85d2369b830eab599b1934e",
    "content_factory/tests/fixtures/p2/failure-codes.pre-p2.json": "5dc161ae1f02212f3898ec0a2bc4bee347ccbc0cf8c26cf640ced545dd4d8b3e",
}
FIXTURE_PATH = ROOT / "content_factory/tests/fixtures/p2/failure-codes.pre-p2.json"
OVERLAY_PATH = ROOT / "content_factory/failure_registry_pre_p2.json"


def _sha(path) -> str:
    return hashlib.sha256((ROOT / path).read_bytes()).hexdigest()


def _fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_bytes())


def _fixture_by_code() -> dict:
    """The pre-P2 registry's ``by_code``, built the way main's loader built it."""
    by_code = {}
    for entry in _fixture()["codes"]:
        by_code[entry["code"]] = entry
        for alias in entry.get("aliases", []):
            by_code[alias] = entry
    return by_code


def _all_names() -> set:
    return set(contract.load_registry()["by_code_v2"]) | set(_fixture_by_code())


class VendoredRegistryTests(SimpleTestCase):
    """Acceptance: the backend registry-hash test passes."""

    def test_lock_digests_verify_and_vendor_check_passes(self):
        from scripts.check_failure_contract import ARTIFACTS, verify_vendor
        lock = json.loads((ROOT / "contracts/failure-codes.lock.json").read_text())
        self.assertRegex(lock["source_revision"], r"^[0-9a-f]{40}$")
        self.assertEqual(set(lock["files"]), set(ARTIFACTS))
        for name, digest in lock["files"].items():
            with self.subTest(name=name):
                self.assertEqual(_sha(name), digest)
        verify_vendor(ROOT)

    def test_vendored_files_equal_cf_registry_bytes(self):
        lock = json.loads((ROOT / "contracts/failure-codes.lock.json").read_text())
        for name, digest in VENDORED_SHA256.items():
            with self.subTest(name=name):
                self.assertEqual(_sha(name), digest)
                if name in lock["files"]:
                    self.assertEqual(lock["files"][name], digest)

    def test_the_checker_passes_on_this_tree(self):
        from scripts.check_failure_contract import check_emitters
        errors, rows = check_emitters(ROOT)
        self.assertEqual(errors, [])
        self.assertTrue(rows)


class PreP2ViewEquivalenceTests(SimpleTestCase):
    """L4, IF-P2-03 test (1): by_code is the pre-P2 registry, code for code."""

    def test_by_code_matches_the_pre_p2_fixture_for_every_code(self):
        by_code = contract.load_registry()["by_code"]
        for name, old in _fixture_by_code().items():
            with self.subTest(code=name):
                entry = by_code[name]
                self.assertEqual((entry["failure_class"], entry["retry_policy"], entry.get("action_id"),
                                  entry["legacy"]["retryable"]),
                                 (old["failure_class"], old["retry_policy"], old.get("action_id"),
                                  old["legacy"]["retryable"]))

    def test_codes_cf_already_emits_stay_unregistered_in_the_pre_p2_view(self):
        registry = contract.load_registry()
        overlay = json.loads(OVERLAY_PATH.read_bytes())
        fixture_names = set(_fixture_by_code())
        new_in_overlay = {name for name in overlay if name not in {"actions", "source_revision"} and name not in fixture_names}
        self.assertEqual(new_in_overlay, set(contract.EMITTED_BEFORE_P2))
        for name in contract.EMITTED_BEFORE_P2:
            with self.subTest(code=name):
                self.assertNotIn(name, registry["by_code"])
                self.assertIn(name, registry["by_code_v2"])


class EffectiveEntryEquivalenceTests(TestCase):
    """L4, IF-P2-03 test (2): a startup reads by_code_v2 only with the policy flag on, else exactly by_code."""

    @override_settings(**ALL_FLAGS_ON)
    def test_a_p2_org_reads_the_p2_view_only_with_the_policy_flag(self):
        org = make_p2_org().organization
        registry = contract.load_registry()
        self.assertEqual(registry_policy.effective_entry("SCAFFOLD_PREP_FAILED", org)["retry_policy"], "switch_channel")
        with override_settings(ARTICLES_FAILURE_POLICY_V2_ENABLED=False):
            self.assertEqual(registry_policy.effective_entry("SCAFFOLD_PREP_FAILED", org),
                             registry["by_code"]["SCAFFOLD_PREP_FAILED"])
        self.assertEqual(registry_policy.effective_entry("SCAFFOLD_PREP_FAILED"), registry["by_code"]["SCAFFOLD_PREP_FAILED"])

    def test_flags_off_a_p2_shaped_org_reads_the_pre_p2_view(self):
        org = make_p2_org().organization
        by_code = contract.load_registry()["by_code"]
        for name in sorted(_all_names()):
            with self.subTest(code=name):
                self.assertEqual(registry_policy.effective_entry(name, org), by_code.get(name))


class DirectReaderEquivalenceTests(SimpleTestCase):
    """L4, IF-P2-03 test (3): what reads by_code itself gives the pre-P2 answer, flags off and all on.

    That is ``run_events._registered_failure``. Every pre-P2 code and every code
    a pre-P2 path already emits is compared with the answer on the pre-P2 fixture.
    """

    def _fixture_registry(self):
        """``load_registry`` as main had it: the pre-P2 ``by_code`` and nothing else changed."""
        fixture = {**contract.load_registry(), "by_code": _fixture_by_code()}
        return lambda: fixture

    def _compare(self):
        from .run_events import _registered_failure
        names = sorted(set(_fixture_by_code()) | set(contract.EMITTED_BEFORE_P2))
        with patch.object(contract, "load_registry", self._fixture_registry()):
            today = {name: _registered_failure({"code": name, "failure_class": "repairable"}) for name in names}
        for name in names:
            with self.subTest(code=name):
                self.assertEqual(_registered_failure({"code": name, "failure_class": "repairable"}), today[name])

    def test_flags_off(self):
        self._compare()

    @override_settings(**ALL_FLAGS_ON)
    def test_all_flags_on(self):
        self._compare()


class CanonicalActionIdTests(SimpleTestCase):
    """IF-P2-05: an alias names its canonical ask."""

    def test_canonical_action_id(self):
        self.assertEqual(registry_policy.canonical_action_id("review_setup"), "approve_setup")
        self.assertEqual(registry_policy.canonical_action_id("approve_setup"), "approve_setup")
        self.assertIsNone(registry_policy.canonical_action_id("deploy_site"))
        self.assertIsNone(registry_policy.canonical_action_id("nope"))


class UnknownCodeAndCopyIdTests(TestCase):
    """Acceptance: an injected unknown code produces Working on it (registry half), and copy_id_for."""

    def test_unknown_code_is_working_and_unregistered(self):
        self.assertEqual(registry_policy.founder_copy_id("NOT_A_CODE"), "working")
        self.assertEqual(registry_policy.founder_copy_id(None), "working")
        self.assertFalse(registry_policy.is_registered("NOT_A_CODE"))
        self.assertTrue(registry_policy.is_registered("WEBSITE_SOURCE_CHANGED"))

    @override_settings(**ALL_FLAGS_ON)
    def test_unknown_code_for_a_p2_org_with_the_policy_flag(self):
        org = make_p2_org().organization
        self.assertEqual(registry_policy.copy_id_for("NOT_A_CODE", organization=org, terminal=False, self_heal=None),
                         "working")

    @override_settings(**ALL_FLAGS_ON)
    def test_terminal_items_stop_unless_the_engine_will_act(self):
        from .self_heal_testing import self_heal_receipt
        org = make_p2_org().organization
        # B10: a registered code stops; an unregistered one is ours to fix (below).
        self.assertEqual(registry_policy.copy_id_for("EDITORIAL_REJECTED", organization=org,
                                                     terminal=True, self_heal=None), "stopped")
        acting = self_heal_receipt(next_at="2026-11-01T00:00:00+00:00")
        self.assertEqual(registry_policy.copy_id_for("NOT_A_CODE", organization=org, terminal=True, self_heal=acting),
                         "working")
        for receipt in (self_heal_receipt(next_at=None), self_heal_receipt(next_at="2026-11-01T00:00:00+00:00", capped=True),
                        self_heal_receipt(mode="observe", next_at="2026-11-01T00:00:00+00:00")):
            # B10: an unregistered terminal code is ours to fix, not a plain stop.
            self.assertEqual(registry_policy.copy_id_for("NOT_A_CODE", organization=org, terminal=True,
                                                         self_heal=receipt), "fixing")

    @override_settings(**ALL_FLAGS_ON)
    def test_needs_user_codes_give_their_ask(self):
        org = make_p2_org().organization
        self.assertEqual(registry_policy.copy_id_for("COMPANY_CONTEXT_INCOMPLETE", organization=org, terminal=True,
                                                     self_heal=None), "ask_describe_customer")

    @override_settings(**ALL_FLAGS_ON)
    def test_flag_off_gives_none(self):
        org = make_p2_org().organization
        with override_settings(ARTICLES_FAILURE_POLICY_V2_ENABLED=False):
            self.assertIsNone(registry_policy.copy_id_for("NOT_A_CODE", organization=org, terminal=False, self_heal=None))

    def test_limits_come_from_the_registry(self):
        limits = registry_policy.limits()
        self.assertEqual(limits["pull_requests_per_org_per_day"], 3)
        self.assertEqual(limits["backoff_minutes"], [1, 2, 5, 10, 20, 40, 60])
        self.assertEqual(limits["max_elapsed_hours"], 24)


class CheckerDefectTests(SimpleTestCase):
    """IF-P2-01 and IF-P2-27: the checker names every registry and fragment defect."""

    def _registry(self):
        return deepcopy(json.loads((ROOT / "contracts/failure-codes.json").read_bytes()))

    def test_clean_registry_has_no_v2_errors(self):
        from scripts.check_failure_contract import registry_v2_errors
        self.assertEqual(registry_v2_errors(self._registry()), [])

    def test_each_v2_defect_is_named(self):
        from scripts.check_failure_contract import registry_v2_errors

        def first(registry, predicate):
            return next(entry for entry in registry["codes"] if predicate(entry))

        cases = []
        registry = self._registry()
        first(registry, lambda e: e["failure_class"] == "transient")["founder_copy_id"] = "not_a_copy_id"
        cases.append((registry, "missing_or_unknown_founder_copy_id"))
        registry = self._registry()
        first(registry, lambda e: e["failure_class"] == "transient")["founder_copy_id"] = "ask_review_draft"
        cases.append((registry, "founder_copy_id_class_mismatch"))
        registry = self._registry()
        first(registry, lambda e: True).pop("refund")
        cases.append((registry, "missing_refund_flag"))
        registry = self._registry()
        first(registry, lambda e: e["failure_class"] == "transient")["refund"] = False
        cases.append((registry, "invalid_refund_flag"))
        registry = self._registry()
        first(registry, lambda e: e["failure_class"] == "needs_user")["action_id"] = "review_setup"
        cases.append((registry, "noncanonical_owner_action"))
        registry = self._registry()
        registry["action_aliases"]["review_draft"] = "approve_setup"
        cases.append((registry, "invalid_action_aliases"))
        registry = self._registry()
        registry["retired_actions"] = ["review_draft"]
        cases.append((registry, "invalid_retired_actions"))
        registry = self._registry()
        registry["founder_copy_ids"] = list(reversed(registry["founder_copy_ids"]))
        cases.append((registry, "invalid_founder_copy_ids"))
        registry = self._registry()
        registry["limits"].pop("wall_hours")
        cases.append((registry, "invalid_registry_limits"))
        for registry, defect in cases:
            with self.subTest(defect=defect):
                self.assertTrue(any(defect in error for error in registry_v2_errors(registry)), defect)

    def _fragment_root(self, fragments: dict):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "contracts/failure-emitter-scopes.d").mkdir(parents=True)
        (root / "contracts/failure-emitter-scopes.json").write_bytes((ROOT / "contracts/failure-emitter-scopes.json").read_bytes())
        for name, body in fragments.items():
            (root / "contracts/failure-emitter-scopes.d" / name).write_text(body if isinstance(body, str) else json.dumps(body))
        return root

    def _entry(self, **overrides):
        from scripts.check_failure_contract import site_key
        entry = {"adapter": "nonfailure_category", "allowed_codes_ref": "contracts/failure-codes.json#/codes",
                 "expression": "code", "field": "code", "function": "example", "owner": "backend.example",
                 "path": "content_factory/example.py", "source": "example", "test": "example"}
        entry.update(overrides)
        entry["site_sha256"] = site_key(entry)
        return entry

    def test_fragments_merge_and_each_fragment_defect_is_named(self):
        from scripts.check_failure_contract import load_manifest
        good = self._entry()
        manifest, errors = load_manifest(self._fragment_root({"a.json": {"nonfailure_sites": [good]}}))
        self.assertEqual(errors, [])
        self.assertIn(good, manifest["nonfailure_sites"])
        stale = {**self._entry(function="other"), "function": "renamed"}
        cases = (
            ({"a.json": {"nonfailure_sites": [good]}, "b.json": {"dynamic_adapters": [good]}}, "duplicate site key"),
            ({"a.json": {"constructors": {}}}, "unknown fragment key constructors"),
            ({"a.json": {"coverage": "x"}}, "unknown fragment key coverage"),
            ({"a.json": {"nonfailure_sites": [stale]}}, "stale audit"),
            ({"a.json": "{"}, "invalid JSON"),
            ({"a.json": {"nonfailure_sites": {}}}, "must be a list"),
        )
        for fragments, defect in cases:
            with self.subTest(defect=defect):
                _, errors = load_manifest(self._fragment_root(fragments))
                self.assertTrue(any(defect in error for error in errors), errors)

    def test_a_fragment_audit_whose_site_is_gone_is_stale(self):
        from scripts.check_failure_contract import check_emitters
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for path in [*VENDORED_SHA256, "contracts/failure-codes.lock.json", "contracts/failure-emitter-scopes.json"]:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes((ROOT / path).read_bytes())
        (root / "contracts/failure-emitter-scopes.json").write_text(json.dumps({"dynamic_adapters": [], "nonfailure_sites": []}))
        (root / "contracts/failure-emitter-scopes.d").mkdir()
        (root / "contracts/failure-emitter-scopes.d/x.json").write_text(json.dumps({"nonfailure_sites": [self._entry()]}))
        errors, _ = check_emitters(root)
        self.assertTrue(any("stale emitter audit" in error for error in errors), errors)

    def test_the_overlay_must_match_the_fixture(self):
        from scripts.check_failure_contract import ContractCheckError, check_overlay
        registry = self._registry()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for path in ("content_factory/failure_registry_pre_p2.json", "content_factory/tests/fixtures/p2/failure-codes.pre-p2.json"):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes((ROOT / path).read_bytes())
        check_overlay(root, registry)
        overlay = json.loads((root / "content_factory/failure_registry_pre_p2.json").read_text())
        overlay.pop("SCAFFOLD_PREP_FAILED")
        (root / "content_factory/failure_registry_pre_p2.json").write_text(json.dumps(overlay))
        with self.assertRaisesMessage(ContractCheckError, "stale_pre_p2_overlay"):
            check_overlay(root, registry)
        (root / "content_factory/failure_registry_pre_p2.json").unlink()
        with self.assertRaisesMessage(ContractCheckError, "missing_or_unreadable_pre_p2_overlay"):
            check_overlay(root, registry)

    def test_the_loader_fails_closed_without_the_overlay(self):
        contract.load_registry.cache_clear()
        self.addCleanup(contract.load_registry.cache_clear)
        with patch.object(contract, "PRE_P2_OVERLAY_PATH", ROOT / "content_factory/does-not-exist.json"):
            with self.assertRaisesMessage(contract.FailureContractError, "invalid_registry_overlay"):
                contract.load_registry()
        contract.load_registry.cache_clear()
        self.assertIn("by_code_v2", contract.load_registry())
