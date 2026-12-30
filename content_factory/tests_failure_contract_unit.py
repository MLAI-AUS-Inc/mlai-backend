"""The list of failure codes and what this server may send of it; never creates a database."""
import ast
from copy import deepcopy
from pathlib import Path

from django.test import SimpleTestCase

from .website_contract import WebsiteAuthorityError


class RegistryTests(SimpleTestCase):
    def test_a_sandbox_or_sdk_fault_gives_the_points_back_and_never_asks_the_founder(self):
        """The writer's own faults come as registered codes, never as a nameless failure."""
        from .website_failure_contract import load_registry
        registry = load_registry()["by_code_v2"]
        for code, classification in (("sdk_controller_failed", "transient"), ("sdk_model_request_refused", "transient"),
                ("sandbox_unavailable", "transient"), ("sandbox_authority_changed", "unsupported"),
                ("sandbox_integrity_violation", "unsupported")):
            with self.subTest(code=code):
                entry = registry[code]
                self.assertIs(entry["refund"], True)
                self.assertEqual(entry["failure_class"], classification)
                self.assertEqual(entry["founder_copy_id"], "working" if classification == "transient" else "stopped")
                self.assertEqual(entry["retry_policy"], "retry_same_step" if classification == "transient" else "stop_contract")
                self.assertIsNone(entry["action_id"])

    def test_a_refusal_has_one_plain_shape(self):
        error = WebsiteAuthorityError("arbitrary-historical-code", "Historical", retryable=True)
        self.assertEqual(error.as_dict(), {"allowed": False, "error": "arbitrary-historical-code", "code": "arbitrary-historical-code",
            "detail": "Historical", "retryable": True, "fieldErrors": []})


class AuthorityCodeRegistryTests(SimpleTestCase):
    """CI: every code a WebsiteAuthorityError is raised with has a registry class."""

    # Raised today without a registry row; the registry is vendored from
    # Content Factory, so this one waits for its row there. Remove it from
    # this set when the row lands (the test fails until you do).
    AWAITING_REGISTRY_ROW = frozenset({
        "company_billing_founder_unavailable",
    })

    def raised_codes(self):
        root = Path(__file__).resolve().parents[1]
        found = {}
        for path in root.rglob("*.py"):
            parts = path.relative_to(root).parts
            if ("migrations" in parts or "tests" in parts or path.name.startswith("tests") or parts[0] in {".venv", "node_modules"}):
                continue
            try:
                tree = ast.parse(path.read_text())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "WebsiteAuthorityError"
                        and node.args):
                    for code in self.literal_codes(node.args[0]):
                        found.setdefault(code, f"{path.relative_to(root)}:{node.lineno}")
        return found

    def literal_codes(self, node):
        """The literal codes an argument can evaluate to: a string, either side of ``a if c else b``, an ``or`` default."""
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) and node.value else []
        if isinstance(node, ast.IfExp):
            return self.literal_codes(node.body) + self.literal_codes(node.orelse)
        if isinstance(node, ast.BoolOp):
            return [code for value in node.values for code in self.literal_codes(value)]
        return []

    def test_every_raised_authority_code_has_a_registry_class(self):
        from .website_failure_contract import CLASSES, load_registry
        registry = load_registry()["by_code_v2"]
        found = self.raised_codes()
        self.assertGreater(len(found), 5)
        missing = {code: where for code, where in found.items() if code not in registry and code not in self.AWAITING_REGISTRY_ROW}
        self.assertEqual(missing, {})
        for code in set(found) - self.AWAITING_REGISTRY_ROW:
            self.assertIn(registry[code]["failure_class"], CLASSES, code)
        self.assertEqual({code for code in self.AWAITING_REGISTRY_ROW if code in registry}, set(),
            "A code waiting for its registry row now has one; drop it from AWAITING_REGISTRY_ROW.")


class ScannerTests(SimpleTestCase):
    def test_real_production_inventory_is_registered(self):
        from scripts.check_failure_contract import check_emitters
        errors, rows = check_emitters()
        self.assertEqual(errors, [])
        self.assertGreater(len(rows), 100)

    def test_dynamic_audits_are_exact_and_bounded(self):
        import json
        from scripts.check_failure_contract import ROOT, inventory, site_key
        manifest = json.loads((ROOT / "contracts/failure-emitter-scopes.json").read_text())
        rows = {site_key(row): row for row in inventory()}
        for audit in manifest["dynamic_adapters"] + manifest["nonfailure_sites"]:
            self.assertIn(audit["site_sha256"], rows)
            self.assertTrue(audit["source"])
            self.assertTrue(audit["owner"])
            self.assertEqual(audit["allowed_codes_ref"], "contracts/failure-codes.json#/codes")
            self.assertNotIn("*", audit["path"] + audit["function"] + audit["source"])
            for field in ("path", "function", "field", "expression"):
                self.assertEqual(audit[field], rows[audit["site_sha256"]][field])

    def test_article_price_admission_sites_are_exact_financial_denials(self):
        import json
        from scripts.check_failure_contract import ROOT, inventory, site_key
        manifest = json.loads((ROOT / "contracts/failure-emitter-scopes.json").read_text())
        expected = {
            ("integrations/services/article_generation.py", "_article_billing_user", "exc.code"),
            ("integrations/services/article_generation.py", "_original_article_admission_points", "'content_factory_billing_key_conflict'"),
        }
        audits = [entry for entry in manifest["nonfailure_sites"] if entry["owner"] == "backend.article_pricing"]
        self.assertEqual({(entry["path"], entry["function"], entry["expression"]) for entry in audits}, expected)
        self.assertEqual(len(audits), 2)
        rows = {site_key(row): row for row in inventory()}
        for entry in audits:
            self.assertEqual(entry["adapter"], "nonfailure_category")
            self.assertEqual(entry["field"], "code")
            self.assertEqual(entry["test"], f"{__name__}.ScannerTests.test_article_price_admission_sites_are_exact_financial_denials")
            self.assertIn("not a causal Articles run failure", entry["category"])
            self.assertIn(entry["site_sha256"], rows)

    def test_article_financial_audit_does_not_cover_another_function_or_code(self):
        import json
        from scripts.check_failure_contract import ROOT, check_emitters
        root, _ = self.fixture_root()
        path = "integrations/services/article_generation.py"
        audit = next(entry for entry in json.loads((ROOT / "contracts/failure-emitter-scopes.json").read_text())["nonfailure_sites"]
            if entry["path"] == path and entry["function"] == "_original_article_admission_points")
        (root / "contracts/failure-emitter-scopes.json").write_text(json.dumps({"dynamic_adapters": [], "nonfailure_sites": [audit]}))
        module = root / path
        module.parent.mkdir(parents=True)
        source = 'def _original_article_admission_points():\n    error.code = "content_factory_billing_key_conflict"\n'
        module.write_text(source)
        self.assertEqual(check_emitters(root)[0], [])
        for changed in (source.replace("_original_article_admission_points", "other_billing_function"),
                source.replace("content_factory_billing_key_conflict", "unreviewed_billing_code")):
            with self.subTest(changed=changed):
                module.write_text(changed)
                errors, _ = check_emitters(root)
                self.assertTrue(any("unregistered code literal" in error for error in errors))
                self.assertTrue(any("stale emitter audit" in error for error in errors))

    def test_ast_covers_constructor_mutations_constants_enums_and_finite_strings(self):
        from scripts.check_failure_contract import python_emissions
        source = '''
BASE = "SLOT_"
class Kind:
    VALUE = "TEMPLATE_VALIDATION_FAILED"
def emit():
    code = "DIRECTORY_STYLE_REVIEW_FAILED"
    WebsiteAuthorityError(code, "reason")
    value = {"error_code": Kind.VALUE}
    value["blocking_code"] = f"{BASE}MISSING"
    value.update(reasonCode="worker_unavailable")
    value.setdefault("errorCode", "ARTICLE_DIRECTORY_AGENT_BUDGET")
'''
        rows = python_emissions(source, "content_factory/fixture.py")
        literals = {code for row in rows for code in row["literals"] or []}
        self.assertEqual(literals, {"DIRECTORY_STYLE_REVIEW_FAILED", "TEMPLATE_VALIDATION_FAILED", "SLOT_MISSING", "worker_unavailable", "ARTICLE_DIRECTORY_AGENT_BUDGET"})

    def fixture_root(self):
        import hashlib, json, tempfile
        from pathlib import Path
        from scripts.check_failure_contract import ARTIFACTS, ROOT, SOURCE_REPOSITORY
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "contracts").mkdir()
        (root / "content_factory").mkdir()
        files = {}
        for name in ARTIFACTS:
            raw = (ROOT / name).read_bytes()
            (root / name).write_bytes(raw)
            files[name] = hashlib.sha256(raw).hexdigest()
        lock = {"schema_version": 1, "source_repository": SOURCE_REPOSITORY, "source_revision": "a" * 40, "files": files}
        (root / "contracts/failure-codes.lock.json").write_text(json.dumps(lock))
        (root / "contracts/failure-emitter-scopes.json").write_text(json.dumps({"dynamic_adapters": [], "nonfailure_sites": []}))
        # P2: the checker also verifies the vendored pre-P2 overlay against its fixture.
        from scripts.check_failure_contract import OVERLAY_PATH, PRE_P2_FIXTURE_PATH
        for name in (OVERLAY_PATH, PRE_P2_FIXTURE_PATH):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes((ROOT / name).read_bytes())
        return root, lock

    def test_unknown_literal_and_unbounded_dynamic_fail_with_safe_locations(self):
        from scripts.check_failure_contract import check_emitters
        root, _ = self.fixture_root()
        (root / "content_factory/example.py").write_text('def emit(foreign):\n    WebsiteAuthorityError("ghp_private_literal", "bad")\n    return {"error_code": foreign.code}\n')
        errors, _ = check_emitters(root)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("example.py:" in error for error in errors))
        self.assertNotIn("ghp_private_literal", str(errors))

    def test_one_byte_digest_mutable_pin_and_missing_remote_access_fail(self):
        import json
        from scripts.check_failure_contract import verify_vendor, ContractCheckError, ARTIFACTS
        root, lock = self.fixture_root()
        verify_vendor(root)
        with self.assertRaisesRegex(ContractCheckError, "READ_TOKEN_required"):
            verify_vendor(root, remote=True)
        artifact = root / ARTIFACTS[0]
        original = artifact.read_bytes()
        artifact.write_bytes(original + b" ")
        with self.assertRaisesRegex(ContractCheckError, "vendor_digest_mismatch"):
            verify_vendor(root)
        artifact.write_bytes(original)
        lock["source_revision"] = "main"
        (root / "contracts/failure-codes.lock.json").write_text(json.dumps(lock))
        with self.assertRaisesRegex(ContractCheckError, "immutable_commit"):
            verify_vendor(root)

    def test_remote_parity_uses_exact_revision_and_reports_changed_bytes_as_drift(self):
        import json
        from scripts.check_failure_contract import verify_vendor, ARTIFACTS, canonical_bytes
        root, lock = self.fixture_root()
        seen = []
        def fetch(path, revision, token):
            seen.append((path, revision))
            self.assertEqual(token, "synthetic-read-only")
            return (root / path).read_bytes()
        self.assertEqual(verify_vendor(root, remote=True, token="synthetic-read-only", fetch=fetch), [])
        self.assertEqual(seen, [(path, lock["source_revision"]) for path in ARTIFACTS])
        registry = json.loads((root / ARTIFACTS[0]).read_text())
        first, second = registry["codes"][0], registry["codes"][1]
        peer = deepcopy(registry)
        peer["codes"] = [dict(first, failure_class="transient" if first["failure_class"] != "transient" else "unsupported"),
                         dict(second, code="FUTURE_CF_CODE"), *registry["codes"][2:]]
        def drifted(path, revision, token):
            return canonical_bytes(peer) if path == ARTIFACTS[0] else b"changed"
        drift = verify_vendor(root, remote=True, token="synthetic-read-only", fetch=drifted)
        self.assertIn(f"DRIFT {ARTIFACTS[0]}: only in Content Factory: FUTURE_CF_CODE", drift)
        self.assertIn(f"DRIFT {ARTIFACTS[0]}: only here: {second['code']}", drift)
        self.assertTrue(any(line.startswith(f"DRIFT {ARTIFACTS[0]}: {first['code']} is {first['failure_class']} here") for line in drift))
        self.assertIn(f"DRIFT {ARTIFACTS[1]}: bytes differ from the pinned Content Factory revision", drift)
        hostile = verify_vendor(root, remote=True, token="synthetic-read-only",
                                fetch=lambda path, *args: canonical_bytes({"codes": [{"code": "token=ghp_private", "failure_class": "x"}]}) if path == ARTIFACTS[0] else (root / path).read_bytes())
        self.assertNotIn("ghp_private", str(hostile))
