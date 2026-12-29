"""Actual snapshot/binding control flow with in-memory seams, not SQL tests."""
import ast
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
import traceback
from unittest.mock import Mock

from .tests_editorial_dispatch_unit import selected_brief  # Isolated dummy settings, no app/DB setup.
from .dispatch_binding import require_our_article
from .editorial_run_state import BRIEF_KEYS, EditorialRunConflict, merge_editorial_run_snapshot
from .website_contract import WebsiteAuthorityError
from .research_delivery import DELIVERY_KEY
from .run_state import ACTIVE_RUN_STATUSES, ARTICLE_WORKFLOWS, active_retry_signal, clear_obsolete_active_run_blockers, stale_execution_event, merge_reliability_fields
from django.db import OperationalError
from rest_framework import status
from rest_framework.response import Response
from workflow_runs.serializers import ContentFactoryRunSyncSerializer


def admitted_snapshot():
    import hashlib
    import json
    from .tests_editorial_catalog_unit import approved_catalog
    from .editorial_catalog import catalog_payload
    current = catalog_payload(approved_catalog())
    result = snapshot()
    selected = {"brief": selected_brief(), "audience": current["audience_options"][0], "offer": current["cta_options"][0]}
    result["run_request"]["editorial_admission"] = {
        "schema_version": "2026-09-11.1", "checked_at": "2026-09-11T00:00:00+00:00",
        "domain": "example.test", "github_repo": "fixture/site", **selected,
        "selection_sha256": hashlib.sha256(json.dumps(selected, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest(),
    }
    return result


class EditorialAdmissionSnapshotTests(unittest.TestCase):
    def test_sparse_snapshot_preserves_exact_admission_without_reapproval(self):
        original = admitted_snapshot()
        merged = merge_editorial_run_snapshot(original, {"workflow": "article_generation", "run_request": {}})
        self.assertEqual(merged["run_request"]["editorial_admission"], original["run_request"]["editorial_admission"])

    def test_admission_cannot_be_cleared_changed_or_detached_from_its_brief(self):
        for change in (None, {}, "invalid", {"checked_at": "2026-09-11T01:00:00+00:00"},
                       {"domain": "other.example"}, {"selection_sha256": "0" * 64}):
            with self.subTest(change=change):
                original = admitted_snapshot()
                incoming = deepcopy(original)
                value = incoming["run_request"]["editorial_admission"]
                incoming["run_request"]["editorial_admission"] = {**value, **change} if isinstance(change, dict) and change else change
                with self.assertRaises(EditorialRunConflict):
                    merge_editorial_run_snapshot(original, incoming)

    def test_first_seen_observation_requires_a_matching_brief_and_domain(self):
        for where in ("brief", "domain", "repository"):
            with self.subTest(where=where):
                incoming = admitted_snapshot()
                if where == "brief":
                    incoming["run_request"].pop("editorial_brief")
                elif where == "domain":
                    incoming["domain"] = "other.example"
                else:
                    incoming["run_request"]["github_repo"] = "fixture/other"
                with self.assertRaises(EditorialRunConflict):
                    merge_editorial_run_snapshot(None, incoming)

    def test_valid_first_observation_and_later_retirement_failure_retain_history(self):
        original = admitted_snapshot()
        self.assertEqual(merge_editorial_run_snapshot(None, original), original)
        merged = merge_editorial_run_snapshot(original, {"workflow": "article_generation", "status": "blocked", "error": "Offer retired"})
        self.assertEqual(merged["error"], "Offer retired")
        self.assertEqual(merged["run_request"]["editorial_admission"], original["run_request"]["editorial_admission"])


def snapshot(brief=True):
    return {"workflow": "article_generation", "domain": "example.test", "status": "running",
            "run_request": {"client_request_id": "dispatch-key", **({"editorial_brief": selected_brief()} if brief else {})}}


class EditorialSnapshotContractTests(unittest.TestCase):
    def test_sparse_snapshot_preserves_original_brief_and_key_without_mutating_inputs(self):
        existing, incoming = snapshot(), {"workflow": "confirmed_topic", "status": "running", "run_request": {"worker_only": 1}}
        originals = deepcopy((existing, incoming))
        merged = merge_editorial_run_snapshot(existing, incoming)
        self.assertEqual(merged["run_request"], {"editorial_brief": selected_brief(), "client_request_id": "dispatch-key", "worker_only": 1})
        self.assertEqual(merged["domain"], "example.test")
        self.assertEqual((existing, incoming), originals)

    def test_known_brief_cannot_change_reader_task_offer_country_or_no_offer(self):
        for change in ({"reader_task": "A different task"}, {"offer_id": "other"}, {"country": "NZ"},
                       {"acceptance_criteria": ["Different test"]}, {"distinct_contribution": "A different contribution"},
                       {"audience_version": 2}, {"conversion_intent": "none", "offer_id": None, "offer_version": None, "no_offer_reason": "Changed"}):
            with self.subTest(change=change), self.assertRaises(EditorialRunConflict):
                incoming = snapshot()
                incoming["run_request"]["editorial_brief"].update(change)
                merge_editorial_run_snapshot(snapshot(), incoming)

    def test_known_brief_cannot_be_cleared_or_replaced_by_ambiguous_aliases(self):
        for value in (None, {}, [], "", False):
            with self.subTest(value=value), self.assertRaises(EditorialRunConflict):
                merge_editorial_run_snapshot(snapshot(), {**snapshot(), "run_request": {"editorialBrief": value}})
        with self.assertRaises(EditorialRunConflict):
            merge_editorial_run_snapshot(snapshot(), {**snapshot(), "run_request": {"editorialBrief": None, "editorial_brief": selected_brief()}})

    def test_identical_camel_case_is_canonicalized_and_no_offer_remains_explicit(self):
        old = snapshot()
        brief = old["run_request"]["editorial_brief"]
        brief.update(conversion_intent="none", offer_id=None, offer_version=None, no_offer_reason="Learning")
        incoming = {**snapshot(), "run_request": {"editorialBrief": deepcopy(brief)}}
        merged = merge_editorial_run_snapshot(old, incoming)
        self.assertEqual(merged["run_request"]["editorial_brief"], brief)
        self.assertNotIn("editorialBrief", merged["run_request"])

    def test_tenant_workflow_and_dispatch_key_cannot_be_retargeted(self):
        for change in ({"domain": "other.test"}, {"workflow": "repo_scan"},
                       {"run_request": {"domain": "other.test"}}, {"run_request": {"client_request_id": "other-key"}}):
            with self.subTest(change=change), self.assertRaises(EditorialRunConflict):
                merge_editorial_run_snapshot(snapshot(), {**snapshot(), **change})

    def test_first_seen_brief_is_structural_observation_not_generated_approval(self):
        incoming = snapshot()
        merged = merge_editorial_run_snapshot(None, incoming)
        self.assertEqual(merged, incoming)
        self.assertNotIn("approved_by", merged["run_request"])
        self.assertNotIn("editorial_brief", merge_editorial_run_snapshot(snapshot(False), {"workflow": "article_generation", "run_request": {}})["run_request"])

    def test_history_can_record_a_failure_without_revalidating_a_retired_offer(self):
        result = merge_editorial_run_snapshot(snapshot(), {"workflow": "article_generation", "status": "blocked", "error": "Offer retired", "run_request": {}})
        self.assertEqual(result["error"], "Offer retired")
        self.assertEqual(result["run_request"]["editorial_brief"], selected_brief())

    def test_malformed_stored_decision_is_not_overwritten_as_repair(self):
        old = snapshot()
        old["run_request"]["editorial_brief"] = {"audience_id": "BUILDER"}
        with self.assertRaisesRegex(EditorialRunConflict, "Stored"):
            merge_editorial_run_snapshot(old, snapshot())

    def test_catalog_free_null_and_non_article_requests_keep_legacy_shape(self):
        for incoming in ({"workflow": "repo_scan", "run_request": {}},
                         {"workflow": "article_generation", "run_request": {"editorial_brief": None}},
                         {"workflow": "repo_scan", "run_request": None}):
            with self.subTest(incoming=incoming):
                self.assertEqual(merge_editorial_run_snapshot(None, incoming), incoming)

    def test_validation_error_traceback_does_not_include_private_brief_input(self):
        incoming = snapshot()
        incoming["run_request"]["editorial_brief"]["reader_task"] = {"secret": "private-fixture-do-not-log"}
        try:
            merge_editorial_run_snapshot(None, incoming)
        except EditorialRunConflict:
            self.assertNotIn("private-fixture-do-not-log", traceback.format_exc())
        else:
            self.fail("Malformed brief was accepted")

    def test_stored_embedded_domain_cannot_disagree_with_the_run(self):
        existing = snapshot()
        existing["run_request"]["domain"] = "other.test"
        with self.assertRaises(EditorialRunConflict):
            merge_editorial_run_snapshot(existing, {"workflow": "article_generation", "run_request": {}})

    def test_every_article_workflow_alias_keeps_the_same_decision(self):
        for workflow in ARTICLE_WORKFLOWS:
            with self.subTest(workflow=workflow):
                self.assertEqual(merge_editorial_run_snapshot(snapshot(), {"workflow": workflow})["run_request"]["editorial_brief"], selected_brief())


class EditorialSnapshotPersistenceSeamTests(unittest.TestCase):
    def test_actual_put_preserves_backend_charge_fields_omitted_by_worker(self):
        billing = {"roo_points_ledger_id": "synthetic-charge", "roo_points_cost": 6,
                   "roo_points_authorized": True, "roo_points_billing_status": "charged"}
        self.existing.run_request.update(billing)
        response = self.put({"workflow": "article_generation", "status": "running", "run_request": {"worker_only": True}})
        self.assertEqual(response.status_code, 200)
        for key, value in billing.items():
            self.assertEqual(self.existing.run_request.get(key), value)
        self.assertTrue(self.existing.run_request["worker_only"])

    def test_worker_cannot_change_charge_fields_or_create_billing_authorization(self):
        self.existing.run_request.update(roo_points_ledger_id="synthetic-charge", roo_points_cost=6)
        before = deepcopy(self.existing.run_request)
        for change in ({"roo_points_ledger_id": "forged"}, {"roo_points_ledger_id": None}, {"roo_points_cost": 0}):
            with self.subTest(change=change):
                writes = self.ns["ContentFactoryRunStep"].objects.update_or_create.call_count
                response = self.put({"workflow": "article_generation", "status": "running", "run_request": change})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.existing.run_request, before)
                self.assertEqual(self.ns["ContentFactoryRunStep"].objects.update_or_create.call_count, writes)
        self.existing.run_request = snapshot()["run_request"]
        response = self.put({"workflow": "article_generation", "status": "running", "run_request": {"roo_points_authorized": True}})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("roo_points_authorized", self.existing.run_request)

    def test_first_worker_snapshot_cannot_create_a_charge_or_authorization(self):
        response = self.put({"workflow": "auto_discovery", "status": "running", "run_request": {
            "worker_only": True, "roo_points_ledger_id": "forged", "roo_points_authorized": True,
        }}, run_id="worker-created")
        self.assertEqual(response.status_code, 201)
        saved = self.rows["worker-created"].run_request
        self.assertTrue(saved["worker_only"])
        self.assertFalse(any(key.startswith("roo_points_") for key in saved))

    def test_actual_put_preserves_admission_and_rejects_clear_before_step_writes(self):
        original = admitted_snapshot()["run_request"]
        self.existing.run_request = deepcopy(original)
        response = self.put({"workflow": "article_generation", "status": "running"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.existing.run_request["editorial_admission"], original["editorial_admission"])
        writes = self.ns["ContentFactoryRunStep"].objects.update_or_create.call_count
        response = self.put({"workflow": "article_generation", "status": "running", "run_request": {"editorial_admission": None},
                             "step_states": {"research": {"status": "running"}}})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.ns["ContentFactoryRunStep"].objects.update_or_create.call_count, writes)
        self.assertEqual(self.existing.run_request["editorial_admission"], original["editorial_admission"])

    def test_actual_binding_preserves_admission_in_partial_callback_row(self):
        original = admitted_snapshot()
        token = self.add_row("dispatch-key", original)
        real = self.add_row("remote-run", {**snapshot(False), "run_request": {"worker_only": 1}, "status": "running"})
        result = self.ns["bind_dispatch_token_run"](client_request_id="dispatch-key", remote_run_id="remote-run")
        self.assertIs(result, real)
        self.assertEqual(real.run_request["editorial_admission"], original["run_request"]["editorial_admission"])
        token.delete.assert_called_once()

    def setUp(self):
        self.in_transaction = False
        self.calls = []
        self.rows = {}
        self.model = SimpleNamespace(objects=Mock())
        self.steps = SimpleNamespace(objects=Mock())
        self.attempts = SimpleNamespace(objects=Mock())
        self.model.objects.select_for_update.return_value.prefetch_related.return_value.filter.side_effect = self.locked_query
        self.model.objects.select_for_update.return_value.prefetch_related.return_value.get_or_create.side_effect = self.get_or_create
        self.model.objects.select_for_update.return_value.filter.side_effect = self.locked_query
        self.model.objects.filter.side_effect = self.query
        self.model.objects.update_or_create.side_effect = self.save_snapshot
        self.ns = {
            "__name__": "content_factory.service_views", "__package__": "content_factory",
            "transaction": SimpleNamespace(atomic=self.atomic), "ContentFactoryRun": self.model,
            "ContentFactoryRunStep": self.steps, "ContentFactoryRunStepAttempt": self.attempts,
            "ContentFactoryRunStatus": SimpleNamespace(QUEUED="queued", BLOCKED="blocked", FAILED="failed", DENIED="denied", CANCELLED="cancelled", COMPLETED="completed"),
            "ContentFactoryApprovalState": SimpleNamespace(NOT_REQUIRED="not_required"),
            "ContentFactoryStepStatus": SimpleNamespace(PENDING="pending"),
            "DURABLE_ACTIVE_RUN_STATUSES": ACTIVE_RUN_STATUSES, "sanitize_json_for_postgres": deepcopy,
            "EditorialRunConflict": EditorialRunConflict, "merge_editorial_run_snapshot": merge_editorial_run_snapshot,
            "BRIEF_KEYS": BRIEF_KEYS, "DELIVERY_KEY": DELIVERY_KEY, "deepcopy": deepcopy,
            "clear_obsolete_active_run_blockers": clear_obsolete_active_run_blockers,
            "logger": Mock(), "_rebind_billing_job": Mock(), "status": status, "Response": Response,
            "ContentFactoryRunSyncSerializer": ContentFactoryRunSyncSerializer,
            "ARTICLE_WORKFLOWS": ARTICLE_WORKFLOWS, "active_retry_signal": active_retry_signal,
            "stale_execution_event": stale_execution_event, "merge_reliability_fields": merge_reliability_fields,
            "OperationalError": OperationalError, "connection": SimpleNamespace(vendor="sqlite"),
            "_is_retryable_sqlite_lock": lambda exc: "locked" in str(exc), "time": SimpleNamespace(sleep=Mock()),
            "_is_terminal_run_status": lambda value: value in {"completed", "cancelled", "failed", "denied", "blocked"},
            "_attach_p2_editorial_conflict": lambda *args, **kwargs: None,
            "_serialize_content_factory_run": lambda run: {"run_id": run.run_id, "run_request": deepcopy(run.run_request)},
            # A first report whose run we don't know yet: nothing of ours waits for it.
            "bind_portable_dispatch_snapshot": lambda **report: None,
            "require_our_article": require_our_article, "WebsiteAuthorityError": WebsiteAuthorityError,
        }
        import sys
        from types import ModuleType
        from unittest.mock import patch
        island = ModuleType("content_factory.island_research")
        island.refund_empty_or_failed_research = Mock()
        root = Path(__file__).resolve().parent
        for seam in (patch.dict(sys.modules, {"content_factory.island_research": island}),
                     patch("workflow_runs.models.ContentFactoryRun", self.model)):
            seam.start()
            self.addCleanup(seam.stop)
        names = {"_apply_run_snapshot", "_sync_content_factory_run_snapshot", "_content_factory_run_snapshot_unchanged", "_merge_django_owned_run_result", "_merge_django_owned_run_request", "_run_fields", "_step_fields", "_attempt_fields", "_assign_changed_fields", "_parse_optional_datetime"}
        tree = ast.parse((root / "service_views.py").read_text())
        nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in names) or
                 (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id.startswith("_DJANGO_OWNED_RUN_RESULT_") for t in n.targets))]
        view = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ContentFactoryRunView")
        for name in ("put", "_apply"):
            method = next(n for n in view.body if isinstance(n, ast.FunctionDef) and n.name == name)
            method.name = f"_snapshot{'_' * (not name.startswith('_'))}{name}_under_test"
            nodes.append(method)
        bind_tree = ast.parse((root / "dispatch_binding.py").read_text())
        nodes.extend(n for n in bind_tree.body if isinstance(n, ast.FunctionDef) and n.name in {
            "bind_dispatch_token_run", "run_is_dispatch_token_keyed", "_reviewed_signal_allowed", "_merge_provisional_into_real",
        })
        nodes.insert(0, ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0))
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), "snapshot-functions-under-test", "exec"), self.ns)
        self.view = SimpleNamespace(_apply=lambda request, run_id, payload:
                                    self.ns["_snapshot_apply_under_test"](None, request, run_id, payload))
        self.existing = self.add_row("run-1", snapshot())

    @contextmanager
    def atomic(self):
        self.assertFalse(self.in_transaction)
        self.in_transaction = True
        self.calls.append("transaction")
        try:
            yield
        finally:
            self.in_transaction = False

    def add_row(self, run_id, values):
        base = dict(workflow="article_generation", domain="example.test", github_repo="", slack_user_id="", status="running",
                    current_step="", approval_state="not_required", artifact_root="", step_order=[], acceptance_summary={},
                    verification_summary={}, run_request={}, result={}, error="", resume_available=False)
        base.update(deepcopy(values))
        row = SimpleNamespace(run_id=run_id, pk=len(self.rows) + 1, **base)
        row.steps = SimpleNamespace(all=lambda: [])
        row.save = Mock(side_effect=lambda **kwargs: self.assertTrue(self.in_transaction))
        row.delete = Mock(side_effect=lambda: self.rows.pop(row.run_id))
        self.rows[run_id] = row
        return row

    def query(self, **kwargs):
        return SimpleNamespace(first=lambda: self.rows.get(kwargs.get("run_id")))

    def locked_query(self, **kwargs):
        self.assertTrue(self.in_transaction)
        self.calls.append(("lock", kwargs.get("run_id")))
        return self.query(**kwargs)

    def save_snapshot(self, *, run_id, defaults):
        self.assertTrue(self.in_transaction)
        self.calls.append("write")
        created = run_id not in self.rows
        row = self.rows.get(run_id) or self.add_row(run_id, {})
        for key, value in deepcopy(defaults).items():
            setattr(row, key, value)
        return row, created

    def get_or_create(self, *, run_id, defaults):
        self.assertTrue(self.in_transaction)
        self.calls.append(("get_or_create", run_id))
        if run_id in self.rows:
            return self.rows[run_id], False
        return self.add_row(run_id, defaults), True

    def sync(self, incoming):
        return self.ns["_sync_content_factory_run_snapshot"](run_id="run-1", data=incoming, step_states={})

    def put(self, payload, run_id="run-1"):
        return self.ns["_snapshot_put_under_test"](self.view, SimpleNamespace(data=payload, headers={}), run_id)

    def test_actual_snapshot_preserves_the_brief_and_exact_retry_is_a_noop(self):
        incoming = {"workflow": "article_generation", "domain": "example.test", "status": "running", "run_request": {"worker_only": 1}}
        result, _ = self.sync(incoming)
        self.assertEqual(result.run_request["editorial_brief"], selected_brief())
        self.assertEqual(result.run_request["client_request_id"], "dispatch-key")
        self.model.objects.update_or_create.reset_mock()
        result, _ = self.sync(incoming)
        self.model.objects.update_or_create.assert_not_called()
        self.assertTrue(result._content_factory_sync_unchanged)

    def test_conflicting_brief_keeps_the_saved_brief(self):
        incoming = snapshot()
        incoming["run_request"]["editorial_brief"]["country"] = "NZ"
        result, _ = self.sync(incoming)
        self.assertEqual(result.run_request["editorial_brief"], selected_brief())
        self.assertEqual(result.result["snapshot_drift_v1"]["fields"], {"run_request.editorial_brief": 1})

    def test_active_callback_keeps_brief_and_clears_only_obsolete_blockers(self):
        self.existing.result = {"error": "Old error", "cancellation_reason": "founder"}
        result, _ = self.sync({"workflow": "article_generation", "domain": "example.test", "status": "running", "run_request": {}, "result": {"error": "Old error"}})
        self.assertEqual(result.run_request["editorial_brief"], selected_brief())
        self.assertNotIn("error", result.result)
        self.assertEqual(result.result["cancellation_reason"], "founder")

    def test_binding_keeps_brief_when_callback_record_is_already_nonempty(self):
        token = self.add_row("dispatch-key", snapshot())
        real = self.add_row("remote-run", {**snapshot(False), "run_request": {"worker_only": 1}, "status": "running"})
        result = self.ns["bind_dispatch_token_run"](client_request_id="dispatch-key", remote_run_id="remote-run")
        self.assertIs(result, real)
        self.assertEqual(real.run_request["editorial_brief"], selected_brief())
        self.assertEqual(real.run_request["worker_only"], 1)
        self.assertEqual(real.run_request["client_request_id"], "dispatch-key")
        token.delete.assert_called_once()
        self.assertIn(("lock", "remote-run"), self.calls)

    def test_binding_conflict_preserves_both_rows_without_billing_rebind(self):
        token = self.add_row("dispatch-key", snapshot())
        changed = snapshot()
        changed["run_request"]["editorial_brief"]["country"] = "NZ"
        real = self.add_row("remote-run", changed)
        self.assertIsNone(self.ns["bind_dispatch_token_run"](client_request_id="dispatch-key", remote_run_id="remote-run"))
        token.delete.assert_not_called()
        real.save.assert_not_called()
        self.ns["_rebind_billing_job"].assert_not_called()
        self.assertEqual(real.run_request["editorial_brief"]["country"], "NZ")

    def test_actual_serializer_defaults_do_not_clear_brief_or_domain(self):
        for request in ({}, {"run_request": {}}, {"run_request": None}):
            with self.subTest(request=request):
                response = self.put({"workflow": "article_generation", "status": "running", **request})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["run_request"]["editorial_brief"], selected_brief())
                self.assertEqual(self.existing.domain, "example.test")

    def test_a_first_report_creates_its_run_and_the_same_one_again_changes_nothing(self):
        payload = {**snapshot(False), "workflow": "auto_discovery"}
        response = self.put(payload, "new")
        self.assertEqual((response.status_code, response.data["sync_status"]), (201, "created"))
        response = self.put(payload, "new")
        self.assertEqual((response.status_code, response.data["sync_status"]), (200, "unchanged"))

    def test_a_first_report_brings_no_article_that_nobody_here_asked_for(self):
        for workflow in (*ARTICLE_WORKFLOWS, "repo_scan", "article_system_setup"):
            with self.subTest(workflow=workflow):
                response = self.put({**snapshot(), "workflow": workflow}, "unknown")
                self.assertEqual((response.status_code, response.data["code"], response.data["retryable"]), (409, "portable_dispatch_intent_changed", False))
                self.assertNotIn("unknown", self.rows)

    def test_invalid_first_seen_brief_is_rejected_before_row_creation(self):
        incoming = {**snapshot(), "workflow": "auto_discovery"}
        incoming["run_request"]["editorial_brief"] = {"country": "AU"}
        response = self.put(incoming, "new-invalid")
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("new-invalid", self.rows)
        self.model.objects.select_for_update.return_value.prefetch_related.return_value.get_or_create.assert_not_called()

    def test_creation_race_keeps_what_the_winning_row_knows(self):
        def another_callback_wins(*, run_id, defaults):
            return self.add_row(run_id, {"workflow": "auto_discovery", "run_request": {"client_request_id": "dispatch-key", "roo_points_cost": 3}}), False

        self.model.objects.select_for_update.return_value.prefetch_related.return_value.get_or_create.side_effect = another_callback_wins
        response = self.put({"workflow": "auto_discovery", "domain": "example.test", "status": "running", "run_request": {"worker_only": 1}}, "race-run")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rows["race-run"].run_request, {"client_request_id": "dispatch-key", "roo_points_cost": 3, "worker_only": 1})

    def test_by_meaning_put_accepts_charge_spelling_and_keeps_saved_values(self):
        self.existing.run_request.update(roo_points_ledger_id="123", roo_points_cost=6)
        before = deepcopy(self.existing.run_request)
        incoming = {"workflow": "article_generation", "status": "running",
                    "run_request": {"roo_points_ledger_id": 123, "roo_points_cost": "6"}}
        response = self.put(incoming)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.existing.run_request, before)
        self.assertNotIn("snapshot_drift_v1", self.existing.result)

    def test_by_meaning_put_keeps_the_stored_brief_and_counts_drift(self):
        incoming = snapshot()
        incoming["run_request"]["editorial_brief"]["reader_task"] = "Private conflicting task"
        response = self.put(incoming)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.existing.run_request["editorial_brief"], selected_brief())
        drift = self.existing.result["snapshot_drift_v1"]
        self.assertEqual((drift["count"], drift["fields"]), (1, {"run_request.editorial_brief": 1}))
        self.assertNotIn("Private conflicting task", str(self.existing.result))
        # A worker echo of the counter cannot reset the backend's record.
        self.put({"workflow": "article_generation", "status": "running",
                  "result": {"snapshot_drift_v1": {"schema_version": 1, "count": 0, "fields": {}}}})
        self.assertEqual(self.existing.result["snapshot_drift_v1"]["count"], 1)

    def test_by_meaning_put_still_refuses_a_real_charge_change(self):
        self.existing.run_request.update(roo_points_ledger_id="123", roo_points_cost=6)
        before = deepcopy(self.existing.run_request)
        for change in ({"roo_points_ledger_id": "forged"}, {"roo_points_ledger_id": None}, {"roo_points_cost": 0}):
            with self.subTest(change=change):
                response = self.put({"workflow": "article_generation", "status": "running", "run_request": change})
                self.assertEqual((response.status_code, response.data["retryable"]), (409, False))
                self.assertEqual(self.existing.run_request, before)

    def test_terminal_and_cancelled_callbacks_keep_existing_response_contract(self):
        incoming = {"workflow": "article_generation", "status": "running"}
        self.existing.status = "cancelled"
        self.assertEqual(self.put(incoming).data["error"], "run_cancelled")
        self.existing.status = "completed"
        self.assertEqual(self.put(incoming).data["sync_status"], "ignored_terminal_state")
        # The new ownership selector may read-lock an unmarked row; it must
        # not write a Run or any steps after this legacy terminal response.
        self.assertNotIn("write", self.calls)
        self.steps.objects.update_or_create.assert_not_called()

    def test_sqlite_retry_rereads_before_sync_and_preserves_brief(self):
        calls = 0

        def temporarily_locked(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OperationalError("database is locked")
            return self.locked_query(**kwargs)

        self.model.objects.select_for_update.return_value.prefetch_related.return_value.filter.side_effect = temporarily_locked
        response = self.put({"workflow": "article_generation", "status": "running"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["run_request"]["editorial_brief"], selected_brief())
        self.assertEqual(calls, 2)
        self.ns["time"].sleep.assert_called_once_with(0.25)

    def test_binding_keeps_all_icps_no_offer_and_token_only_context(self):
        for audience in ("SMB", "BUILDER", "FOUNDER_BUILDER", "COMMUNITY", "OUTSIDE"):
            with self.subTest(audience=audience):
                request = snapshot()
                brief = request["run_request"].pop("editorial_brief")
                brief["audience_id"] = audience
                if audience == "OUTSIDE":
                    brief.update(conversion_intent="none", offer_id=None, offer_version=None, no_offer_reason="Intentional learning")
                request["run_request"].update(editorialBrief=brief, billing_context={"source": "fixture"})
                token = self.add_row("dispatch-key", request)
                real = self.add_row("remote-run", {"workflow": "", "domain": "", "run_request": {"worker_only": True}})
                self.assertIs(self.ns["bind_dispatch_token_run"](client_request_id="dispatch-key", remote_run_id="remote-run"), real)
                self.assertEqual(real.run_request["editorial_brief"], brief)
                self.assertNotIn("editorialBrief", real.run_request)
                self.assertEqual(real.run_request["billing_context"], {"source": "fixture"})
                self.assertTrue(real.run_request["worker_only"])
                self.assertEqual(real.domain, "example.test")
                self.assertEqual(real.workflow, "article_generation")
                token.delete.assert_called_once()

    def test_binding_scope_and_key_conflicts_do_not_destroy_the_original(self):
        for change in ({"domain": "other.test"}, {"workflow": "repo_scan"},
                       {"run_request": {"client_request_id": "different"}}, {"run_request": {"editorial_brief": None}}):
            with self.subTest(change=change):
                token = self.add_row("dispatch-key", snapshot())
                real = self.add_row("remote-run", {"run_request": {"worker_only": 1}, **change})
                self.ns["_rebind_billing_job"].reset_mock()
                self.assertIsNone(self.ns["bind_dispatch_token_run"](client_request_id="dispatch-key", remote_run_id="remote-run"))
                token.delete.assert_not_called()
                real.save.assert_not_called()
                self.ns["_rebind_billing_job"].assert_not_called()

    def test_binding_legacy_empty_request_still_copies_without_editorial_approval(self):
        token = self.add_row("dispatch-key", {"workflow": "repo_scan", "run_request": {"client_request_id": "dispatch-key", "topic": "Legacy"}})
        real = self.add_row("remote-run", {"workflow": "repo_scan", "run_request": {}})
        result = self.ns["bind_dispatch_token_run"](client_request_id="dispatch-key", remote_run_id="remote-run")
        self.assertIs(result, real)
        self.assertEqual(real.run_request, token.run_request)
        self.assertNotIn("editorial_brief", real.run_request)

    def test_reviewed_callback_must_match_before_the_dispatch_token_can_move(self):
        key = "reviewed:" + "a" * 64
        request = {"client_request_id": key, "reviewed_research": {"version": 1}, "requested_topic_count": 4}
        token = self.add_row(key, {"workflow": "auto_discovery", "status": "queued", "run_request": request})
        bind = self.ns["bind_dispatch_token_run"]
        signal = {"client_request_id": key, "workflow": token.workflow, "domain": token.domain}
        for changed in ({"domain": "other.test"}, {"run_request": {"requested_topic_count": 1}}):
            self.assertIsNone(bind(client_request_id=key, remote_run_id="remote-run",
                                   authenticated_payload={**signal, **changed}))
        token.save.assert_not_called()
        self.ns["_rebind_billing_job"].assert_not_called()
        self.assertIs(bind(client_request_id=key, remote_run_id="remote-run", authenticated_payload=signal), token)
        self.assertEqual(token.run_request, request)
        self.ns["_rebind_billing_job"].assert_called_once_with(key, "remote-run")

    def test_binding_rename_preserves_request_without_deleting_history(self):
        token = self.add_row("dispatch-key", {**snapshot(), "status": "blocked", "error": "Unconfirmed", "result": {"old": 1}})
        pk = token.pk
        result = self.ns["bind_dispatch_token_run"](client_request_id="dispatch-key", remote_run_id="remote-run")
        self.assertIs(result, token)
        self.assertEqual(token.run_id, "remote-run")
        self.assertEqual(token.pk, pk)
        self.assertEqual(token.run_request, snapshot()["run_request"])
        self.assertEqual(token.status, "queued")
        self.assertEqual(token.result, {})
        token.delete.assert_not_called()
        self.ns["_rebind_billing_job"].assert_called_once_with("dispatch-key", "remote-run")

    def test_actual_put_rejects_clear_and_retarget_before_step_writes(self):
        for change in ({"domain": "other.test"}, {"workflow": "repo_scan"},
                       {"run_request": {"client_request_id": "different"}}):
            with self.subTest(change=change):
                response = self.put({**snapshot(), **change, "step_states": {"research": {"status": "running"}}})
                self.assertEqual(response.status_code, 409)
                self.steps.objects.update_or_create.assert_not_called()
                self.model.objects.update_or_create.assert_not_called()

    def test_actual_put_records_failure_without_changing_the_original_offer(self):
        response = self.put({"workflow": "article_generation", "status": "blocked", "error": "Offer retired"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.existing.error, "Offer retired")
        self.assertEqual(self.existing.run_request["editorial_brief"], selected_brief())


class SavedIdentityTests(unittest.TestCase):
    """Whose run it is and how its article is handed over never comes from the worker."""

    def merge(self, saved, incoming):
        from .service_views import _merge_django_owned_run_request
        return _merge_django_owned_run_request(saved, incoming)

    def test_sparse_snapshots_preserve_and_cannot_replace_saved_connection_identity(self):
        original = {"website_connection_id": "11111111-1111-1111-1111-111111111111",
                    "connection_generation": 2, "repository_id": 42, "connection_target_id": "articles"}
        self.assertEqual(self.merge(original, {}), original)
        for key in original:
            with self.subTest(key=key), self.assertRaises(EditorialRunConflict):
                self.merge(original, {key: None})

    def test_content_only_snapshot_reporting_null_repository_matches_saved_blank(self):
        # Django saves a content-only draft with github_repo "" and the worker
        # snapshot reports it as null (PawShare run 1433c2cf, 29 Oct 2026).
        original = {"github_repo": "", "delivery_mode": "content_only", "delivery_mode_confirmed": True,
                    "client_request_id": "vibe-article-job:1"}
        self.assertEqual(self.merge(original, {**original, "github_repo": None}), original)
        for saved, reported in (("", "owner/site"), ("owner/site", None), ("owner/site", "")):
            with self.subTest(saved=saved, reported=reported), self.assertRaises(EditorialRunConflict):
                self.merge({**original, "github_repo": saved}, {"github_repo": reported})


class LookedUpRunIdentityTests(unittest.TestCase):
    """What the sweep reads at the worker about a run may leave out whose run it is, and never changes it."""

    def setUp(self):
        # Before the fixture, which takes modules that were loaded under it back out.
        from importlib import import_module
        self.reconciliation = import_module("content_factory.reconciliation")
        self.service_views = import_module("content_factory.service_views")
        self.fixture = EditorialSnapshotPersistenceSeamTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.run_row = self.fixture.existing
        self.run_row.github_repo = "fixture/site"
        self.run_row.slack_user_id = "fixture-actor"
        self.run_row.run_request.update(github_repo="fixture/site", repository_id=42)
        self.run_row.result.update(generation=1, state_version=10)
        self.original = deepcopy(self.run_row.run_request)
        self.answer = {"workflow": "article_generation", "status": "running", "generation": 1,
                       "state_version": 11, "result": {"message": "Worker checkpoint"}}

    def adopt(self, answer):
        from unittest.mock import patch
        with patch.object(self.service_views, "_sync_content_factory_run_snapshot",
                          self.fixture.ns["_sync_content_factory_run_snapshot"]):
            return self.reconciliation._adopt_remote_payload(self.run_row, answer)

    def test_a_sparse_answer_keeps_the_domain_the_repository_and_the_founder(self):
        self.assertEqual(self.adopt(self.answer), "running")
        self.assertEqual((self.run_row.github_repo, self.run_row.domain, self.run_row.slack_user_id),
                         ("fixture/site", "example.test", "fixture-actor"))
        self.assertEqual(self.run_row.run_request, self.original)
        self.assertEqual(self.run_row.result["state_version"], 11)

    def test_an_answer_about_somebody_else_changes_nothing(self):
        for change in ({"domain": "other.example"}, {"run_request": {"github_repo": "other/site"}},
                       {"run_request": {"domain": "other.example"}}):
            with self.subTest(change=change), self.assertRaises(EditorialRunConflict):
                self.adopt({**self.answer, **change})
            self.assertEqual(self.run_row.run_request, self.original)
            self.assertEqual(self.run_row.result["state_version"], 10)

    def test_an_older_answer_changes_nothing(self):
        self.adopt({**self.answer, "state_version": 9})
        self.assertEqual(self.run_row.result["state_version"], 10)
        self.assertNotIn("message", self.run_row.result)
