"""The repair engine's foundation: settings, the stamp on every run, private keys and the test helpers.

Covers the acceptance lines for Settings, IF-P2-26,
IF-P2-28 and the IF-P2-24 seam helper.
"""
from __future__ import annotations

from pathlib import Path
import re
import sys

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from organizations.models import Organization

from . import p2_foundation
from .self_heal_testing import (
    ALL_FLAGS_ON, ALL_P2_FLAGS_ON, P2_FLAG_NAMES, P2_SETTING_DEFAULTS, RECEIPT_BUILDERS, fake_provider,
    ops_alert_receipt,
)

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_BLOCK_MARKER = "# The repair engine for runs that stopped (\"self-healing\"), for every startup."


def _settings_block() -> str:
    text = (ROOT / "mlai/settings.py").read_text()
    index = text.index(SETTINGS_BLOCK_MARKER)
    return text[index:]


class P2SettingsTests(SimpleTestCase):
    """Acceptance: Settings."""

    def test_every_setting_exists_with_its_documented_default(self):
        for name, default in P2_SETTING_DEFAULTS.items():
            with self.subTest(name=name):
                self.assertTrue(hasattr(settings, name), name)
                self.assertEqual(getattr(settings, name), default)
        for name in P2_FLAG_NAMES:
            self.assertIs(getattr(settings, name), False)

    def test_all_p2_flags_on_lists_every_boolean_in_the_settings_block(self):
        block = _settings_block()
        booleans = set(re.findall(r'^([A-Z][A-Z0-9_]+) = _env_is_true\("\1", False\)$', block, flags=re.M))
        self.assertEqual(booleans, set(ALL_P2_FLAGS_ON))
        self.assertEqual(len(booleans), 10)
        others = set(re.findall(r'^([A-Z][A-Z0-9_]+) = (?:int\()?os\.getenv\("\1"', block, flags=re.M))
        self.assertEqual(booleans | others, set(P2_SETTING_DEFAULTS))
        self.assertTrue(all(value is True for value in ALL_P2_FLAGS_ON.values()))

    def test_the_settings_block_is_appended_at_the_end(self):
        text = (ROOT / "mlai/settings.py").read_text()
        self.assertGreater(text.index(SETTINGS_BLOCK_MARKER), text.index("COMMUNITY_CHAT_INVITE_RESOLVE_RATE = "))

    def test_env_example_lists_every_setting(self):
        text = (ROOT / ".env.example").read_text()
        for name, default in P2_SETTING_DEFAULTS.items():
            with self.subTest(name=name):
                expected = "false" if default is False else "" if default == "" else str(default)
                self.assertRegex(text, rf"(?m)^{name}={re.escape(expected)}$")

    def test_middleware_and_cors_header(self):
        self.assertEqual(settings.MIDDLEWARE[-1], "content_factory.staff_signals.ThrottleSignalMiddleware")
        self.assertEqual(settings.MIDDLEWARE.count("content_factory.staff_signals.ThrottleSignalMiddleware"), 1)
        self.assertEqual([header for header in settings.CORS_ALLOW_HEADERS if header == "idempotency-key"],
                         ["idempotency-key"])


class P2StampTests(SimpleTestCase):
    """IF-P2-26: ``stamp_run_request`` marks a run the engine may repair, and never changes an existing stamp."""

    @override_settings(**ALL_FLAGS_ON)
    def test_every_startup_gets_the_stamp_once(self):
        payload = {"workflow": "article_generation"}
        for organization in (Organization(domain="a.example.test"), Organization(domain="b.example.test"), None):
            self.assertIs(p2_foundation.stamp_run_request(payload, organization=organization), payload)
            self.assertEqual(payload, {"workflow": "article_generation",
                                       "self_heal_policy_v1": {"version": 1, "cohort": "p2", "failure_policy": "v2"}})
        with override_settings(ARTICLES_FAILURE_POLICY_V2_ENABLED=False):
            self.assertEqual(p2_foundation.policy_stamp(organization), {"version": 1, "cohort": "p2", "failure_policy": "pre_p2"})

    @override_settings(**ALL_FLAGS_ON)
    def test_an_existing_stamp_is_never_changed(self):
        older = {"self_heal_policy_v1": {"version": 1, "cohort": "legacy", "failure_policy": "pre_p2"}, "merge_policy": "backend_worker"}
        self.assertEqual(p2_foundation.stamp_run_request(dict(older), organization=Organization(domain="a.example.test")), older)


class PrivateStrategyKeyTests(SimpleTestCase):
    """IF-P2-28: private bookkeeping never leaves the backend or requests a refresh."""

    KEYS = (
        "self_heal", "startup_team", "founder_notices", "founder_funnel",
        "first_article_commands", "paid_article_commands", "founder_run_commands_v1",
        "editorial_catalog_commands_v1", "founder_library_commands_v1", "founder_review_commands_v1",
        "research_workspace_reset_v1", "test_organization",
    )

    def _strategy(self):
        return {"pillars": [{"slug": "p"}], "ops_alerts": {"a": {"state": "sent"}},
                **{key: {"kept": key} for key in self.KEYS}}

    def test_workers_never_see_them(self):
        from .editorial_catalog import public_strategy
        self.assertEqual(p2_foundation.P2_PRIVATE_STRATEGY_KEYS, self.KEYS)
        self.assertEqual(public_strategy(self._strategy()), {"pillars": [{"slug": "p"}]})

    def test_only_p2_keys_is_not_refresh_eligible(self):
        from .models import OrganizationContentConfig
        from .services import island_refresh_scheduler
        config = OrganizationContentConfig(pillar_strategy={key: {"x": 1} for key in self.KEYS})
        self.assertFalse(island_refresh_scheduler._has_pillar_strategy(config))
        config.pillar_strategy = {**config.pillar_strategy, "ops_alerts": {}, "founder_journey": {}}
        self.assertFalse(island_refresh_scheduler._has_pillar_strategy(config))
        config.pillar_strategy = {**config.pillar_strategy, "audience": "x"}
        self.assertTrue(island_refresh_scheduler._has_pillar_strategy(config))

    def test_result_and_request_keys(self):
        self.assertEqual(p2_foundation.P2_BACKEND_RESULT_KEYS, frozenset(RECEIPT_BUILDERS))
        self.assertEqual(p2_foundation.P2_BACKEND_REQUEST_KEYS, frozenset({"self_heal_policy_v1", "merge_policy", "saved_article", "startup_website_scope"}))

    def test_a_snapshot_cannot_introduce_remove_or_change_the_receipts(self):
        from .service_views import _merge_django_owned_run_result
        from .vibe_marketing_views import _merge_django_owned_article_result
        stored = {key: {"original": key} for key in p2_foundation.P2_BACKEND_RESULT_KEYS}
        forged = {key: {"forged": True} for key in p2_foundation.P2_BACKEND_RESULT_KEYS}
        for merge in (_merge_django_owned_article_result, _merge_django_owned_run_result):
            with self.subTest(merge.__name__):
                self.assertEqual((merge(stored, {}), merge(stored, forged), merge({}, forged)), (stored, stored, {}))


class SeamHelperTests(SimpleTestCase):
    """IF-P2-24: ``_optional`` and the fake-provider helper."""

    def test_missing_then_fake_then_missing(self):
        module = "content_factory.p2_test_only_provider"
        self.assertIsNone(p2_foundation._optional(module, "run"))
        with fake_provider(module, run=lambda: "fake") as fake:
            self.assertIs(sys.modules[module], fake)
            self.assertEqual(p2_foundation._optional(module, "run")(), "fake")
            self.assertIsNone(p2_foundation._optional(module, "absent"))
        self.assertNotIn(module, sys.modules)
        self.assertIsNone(p2_foundation._optional(module, "run"))

    def test_only_import_and_attribute_errors_are_caught(self):
        module = "content_factory.p2_test_only_broken"

        class Exploding:
            def __getattr__(self, name):
                raise RuntimeError("not swallowed")

        sys.modules[module] = Exploding()
        self.addCleanup(sys.modules.pop, module, None)
        p2_foundation._optional.cache_clear()
        with self.assertRaises(RuntimeError):
            p2_foundation._optional(module, "run")


class P2ReceiptBuilderTests(SimpleTestCase):
    def test_every_receipt_has_a_builder(self):
        self.assertEqual(set(RECEIPT_BUILDERS), set(p2_foundation.P2_BACKEND_RESULT_KEYS))
        for key, builder in RECEIPT_BUILDERS.items():
            with self.subTest(key=key):
                receipt = builder()
                self.assertIsInstance(receipt, (dict, list))
        self.assertEqual(RECEIPT_BUILDERS["self_heal_v1"]()["version"], 1)
        self.assertEqual(len(RECEIPT_BUILDERS["staff_actions_v1"](actions=[("retry_now", "done")] * 25)), 20)
        alert = ops_alert_receipt(acknowledged_at="2026-10-31T00:00:00+00:00", acknowledged_by_user_id=3)
        self.assertEqual((alert["acknowledged_at"], alert["acknowledged_by_user_id"]), ("2026-10-31T00:00:00+00:00", 3))

    def test_helpers_are_never_imported_by_production_code(self):
        importers = set()
        for app in ("content_factory", "founder_tools", "community_chat", "integrations", "core", "mlai"):
            for path in (ROOT / app).rglob("*.py"):
                relative = path.relative_to(ROOT).as_posix()
                if (path.name.startswith("tests") or "/tests/" in relative or "/migrations/" in relative
                        or relative == "content_factory/self_heal_testing.py"):
                    continue
                if "self_heal_testing" in path.read_text(encoding="utf-8", errors="ignore"):
                    importers.add(relative)
        self.assertEqual(importers, set())
