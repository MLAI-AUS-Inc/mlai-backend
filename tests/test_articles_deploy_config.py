"""Founder-journey Articles switches reach the host only when a release sets them."""

import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts.validate_articles_deploy_config import (
    COUNT_KEYS, FLAG_KEYS, KEYS, POSITIVE_KEYS, validate, validate_single,
)


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = '[{"start": "2026-11-07T22:00:00Z", "end": "2026-11-08T03:00:00Z"}]'
# The P1 founder journey keys that are neither switches nor counts.
JOURNEY_VALUES = {
    "ARTICLES_RECOVERY_ORGANIZATIONS": "42,43",
    "ARTICLES_RECOVERY_PROVIDERS": "openai-dot,meta-muse,claude-duet,grok-bot",
    "ARTICLES_RECOVERY_DIRECT_PROVIDERS": "meta-muse,grok-bot",
    "ARTICLES_SAVED_PREVIEW_RECOVERY_DOMAINS": "mlai.au,fixture.example.com",
    "ARTICLES_READINESS_DOMAINS": "talathrive.com,fixture.example.com",
    "ARTICLES_SETUP_VISUAL_PREVIEW_DOMAINS": "mlai.au,talathrive.com",
    "ARTICLES_WEBSITE_REMOVAL_CANARY_CONNECTION": "2ff3ff8a-7c45-43ac-9c5d-045f5c704149",
    "WEBSITE_ADAPTER_NEW_CONNECTIONS": "staff",
    "MY_STARTUP_FOUNDER_JOURNEY_V2_LAUNCHED_AT": "2026-11-07T09:00:00+11:00",
    "MY_STARTUP_ONBOARDING_V3_LAUNCHED_AT": "2026-11-21T09:00:00+11:00",
    "MY_STARTUP_FOUNDER_JOURNEY_V2_DISABLED_ORGANIZATIONS": "123, pawshare.com.au",
    "COMMUNITY_CHAT_INVITE_RESOLVE_RATE": "30/minute",
    "CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE": "2026-11-07T09:00:00+11:00",
    "CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE": "2026-11-07T09:00:00+11:00",
}


class ArticlesDeployConfigTests(unittest.TestCase):
    def test_saved_content_read_only_flag_is_explicit_and_strict(self):
        self.assertIn("CONTENT_FACTORY_READ_ONLY", FLAG_KEYS)
        for value in ("true", "false", ""):
            validate({"CONTENT_FACTORY_READ_ONLY": value})
        for value in ("yes", "TRUE", "1", "false\nsecret"):
            with self.assertRaises(ValueError) as caught:
                validate({"CONTENT_FACTORY_READ_ONLY": value})
            self.assertNotIn(value, str(caught.exception))

    def test_every_setting_is_optional(self):
        validate({})
        validate({key: "" for key in KEYS})

    def test_valid_settings_pass(self):
        validate({**{key: "true" for key in FLAG_KEYS},
                  **{key: "0" for key in COUNT_KEYS},
                  **{key: "600" for key in POSITIVE_KEYS},
                  "ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE": "2026-10-30",
                  "ARTICLES_WORKSHOP_WINDOWS": WINDOWS,
                  "ARTICLES_RUN_CONTROL_MODEL_USD": "2.50",
                  "ARTICLES_RUN_CONTROL_MODEL_TOKENS": "400000",
                  **JOURNEY_VALUES})
        validate({"MY_STARTUP_FOUNDER_JOURNEY_V2_LAUNCHED_AT": "2026-11-07T22:00Z",
                  "CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE": "disabled",
                  "MY_STARTUP_FOUNDER_JOURNEY_V2_DISABLED_ORGANIZATIONS": "none",
                  "COMMUNITY_CHAT_INVITE_RESOLVE_RATE": "10/m"})
        validate({**{key: "false" for key in FLAG_KEYS},
                  **{key: "25" for key in COUNT_KEYS},
                  **{key: "1" for key in POSITIVE_KEYS},
                  "ARTICLES_WORKSHOP_WINDOWS": "[]"})
        validate({"ARTICLES_WORKSHOP_WINDOWS":
                  '[{"start":"2026-11-08T09:00+11:00","end":"2026-11-08T14:00+11:00"},'
                  '{"start":"2026-11-15T09:00:00+11:00","end":"2026-11-15T14:00:00+11:00"}]'})

    def test_sdk_control_needs_a_positive_allowance_in_the_same_release(self):
        # Plan B14: the switch never ships without the backend's model allowance.
        for allowance in ({}, {"ARTICLES_RUN_CONTROL_MODEL_USD": "2.50"},
                          {"ARTICLES_RUN_CONTROL_MODEL_TOKENS": "400000"}):
            with self.subTest(allowance=allowance), self.assertRaisesRegex(ValueError, "needs positive"):
                validate({"ARTICLES_RUN_SDK_CONTROL_ENABLED": "true", **allowance})
        for key, value in (("ARTICLES_RUN_CONTROL_MODEL_USD", "0"), ("ARTICLES_RUN_CONTROL_MODEL_USD", "0.0"),
                           ("ARTICLES_RUN_CONTROL_MODEL_USD", "-1"), ("ARTICLES_RUN_CONTROL_MODEL_USD", "1e3"),
                           ("ARTICLES_RUN_CONTROL_MODEL_TOKENS", "0"), ("ARTICLES_RUN_CONTROL_MODEL_TOKENS", "20000001")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError) as caught:
                validate({"ARTICLES_RUN_SDK_CONTROL_ENABLED": "true", "ARTICLES_RUN_CONTROL_MODEL_USD": "2.50",
                          "ARTICLES_RUN_CONTROL_MODEL_TOKENS": "400000", key: value})
            self.assertTrue(str(caught.exception).startswith(key + " must be"))
        validate({"ARTICLES_RUN_SDK_CONTROL_ENABLED": "false"})
        validate({"ARTICLES_RUN_SDK_CONTROL_ENABLED": "true", "ARTICLES_RUN_CONTROL_MODEL_USD": "0.75",
                  "ARTICLES_RUN_CONTROL_MODEL_TOKENS": "1"})

    def test_malformed_settings_fail_without_echoing_them(self):
        for key, value in (("ARTICLES_FREE_FIRST_ARTICLE_ENABLED", "yes-sensitive"),
                           ("ARTICLES_FREE_SETUP_RESEARCH_ENABLED", "TRUE"),
                           ("ARTICLES_FOUNDER_JOURNEY_ALERTS_ENABLED", "1"),
                           ("ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP", "-1"),
                           ("ARTICLES_FREE_SETUP_AUTOFILL_DAILY_CAP", "05"),
                           ("ARTICLES_FREE_FIRST_ARTICLE_SPIKE_THRESHOLD", "2.5"),
                           ("CONTENT_FACTORY_INTERACTIVE_QUEUE_SLOTS", "sensitive"),
                           ("ARTICLES_FOUNDER_JOURNEY_ALERTS_MAX_PER_TICK", "0"),
                           ("AUTH_THROTTLE_IP_VERIFY_PER_10M", "0"),
                           ("AUTH_THROTTLE_IP_CODE_REQUESTS_PER_HOUR", "1_000"),
                           ("ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE", "2026-02-30"),
                           ("ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE", "20261030"),
                           ("CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE", "2026-11-02"),
                           ("CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE", "2026-11-02T10:00:00"),
                           ("CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE", "2026-99-99T10:00:00Z"),
                           ("CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE", "sensitive"),
                           ("CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE", "2026-11-02T10:00:00"),
                           ("ARTICLES_WORKSHOP_WINDOWS", "sensitive"),
                           ("ARTICLES_WORKSHOP_WINDOWS", '{"start": "2026-11-07T22:00:00Z"}'),
                           # A naive time is read as UTC by the scheduler.
                           ("ARTICLES_WORKSHOP_WINDOWS", '[{"start": "2026-11-08T09:00", "end": "2026-11-08T14:00"}]'),
                           ("ARTICLES_WORKSHOP_WINDOWS", '[{"start": "2026-11-08T03:00:00Z", "end": "2026-11-07T22:00:00Z"}]'),
                           ("ARTICLES_WORKSHOP_WINDOWS", '[{"start": "2026-11-07T22:00:00Z", "end": "2026-11-08T03:00:00Z", "sensitive": ""}]'),
                           ("ARTICLES_WORKSHOP_WINDOWS", '[{"start": "2026-11-07T22:00:00Z", "end": "2026-11-31T03:00:00Z"}]'),
                           ("ARTICLES_WORKSHOP_WINDOWS", '[{"start": "2026-11-07T22:00:00Z", "end": "$sensitive"}]'),
                           ("ARTICLES_WORKSHOP_WINDOWS", "[" + ",".join([WINDOWS[1:-1]] * 51) + "]"),
                           ("ARTICLES_FIRST_ARTICLE_GOAL_ENABLED", "true\nsensitive"),
                           ("MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED", "on"),
                           ("COMMUNITY_CHAT_INVITE_TOKEN_MAX_TTL_HOURS", "0"),
                           # The backend ignores a naive launch time, so the launch would never happen.
                           ("MY_STARTUP_FOUNDER_JOURNEY_V2_LAUNCHED_AT", "2026-11-07T09:00:00"),
                           ("MY_STARTUP_FOUNDER_JOURNEY_V2_LAUNCHED_AT", "sensitive"),
                           ("MY_STARTUP_FOUNDER_JOURNEY_V2_DISABLED_ORGANIZATIONS", "pawshare.com.au;sensitive"),
                           ("MY_STARTUP_FOUNDER_JOURNEY_V2_DISABLED_ORGANIZATIONS", "123,,sensitive"),
                           ("MY_STARTUP_FOUNDER_JOURNEY_V2_DISABLED_ORGANIZATIONS", "a" * 2001),
                           ("COMMUNITY_CHAT_INVITE_RESOLVE_RATE", "30/fortnight"),
                           ("COMMUNITY_CHAT_INVITE_RESOLVE_RATE", "0/minute"),
                           ("COMMUNITY_CHAT_INVITE_RESOLVE_RATE", "sensitive"),
                           ("WEBSITE_ADAPTER_NEW_CONNECTIONS", "sensitive")):
            with self.subTest(key=key, value=value[:40]), self.assertRaises(ValueError) as caught:
                validate({key: value})
            self.assertNotIn("sensitive", str(caught.exception))
            self.assertNotIn("2026-", str(caught.exception))
        with self.assertRaises(ValueError):
            validate_single("CONTENT_FACTORY_OPS_SLACK_CHANNEL_ID", "C0123456789")

    def test_host_upsert_accepts_articles_settings_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for name in ("upsert_env_value_from_stdin.sh", "validate_articles_deploy_config.py"):
                shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
            env_file = root / ".env"
            env_file.write_text("REDIS_URL=redis://synthetic\nARTICLES_FREE_FIRST_ARTICLE_ENABLED=false\n")

            def upsert(key, value):
                return subprocess.run(["bash", str(root / "scripts/upsert_env_value_from_stdin.sh"), key],
                    input=value, text=True, capture_output=True, env={"PATH": os.defpath}, check=False)

            for key in KEYS:
                if key in FLAG_KEYS:
                    value = "true"
                elif key == "ARTICLES_FOUNDER_JOURNEY_ALERTS_SINCE":
                    value = "2026-10-30"
                elif key == "ARTICLES_WORKSHOP_WINDOWS":
                    value = WINDOWS
                elif key in JOURNEY_VALUES:
                    value = JOURNEY_VALUES[key]
                else:
                    value = "7"
                result = upsert(key, value)
                self.assertEqual(result.returncode, 0, (key, result.stderr))
            before = env_file.read_bytes()
            for key, value in (("ARTICLES_FREE_FIRST_ARTICLE_ENABLED", "sensitive"),
                               ("ARTICLES_TTHUYNH_FIXTURE_NESTED_REVIEW_ENABLED", "sensitive"),
                               ("AUTH_THROTTLE_IP_VERIFY_PER_10M", "0"),
                               ("ARTICLES_WORKSHOP_WINDOWS", '[{"start": "sensitive"}]')):
                result = upsert(key, value)
                self.assertNotEqual(result.returncode, 0, key)
                self.assertNotIn("sensitive", result.stdout + result.stderr)
            self.assertNotEqual(upsert("ARTICLES_FREE_SETUP_RESEARCH_ENABLED", "").returncode, 0)
            self.assertEqual(env_file.read_bytes(), before)
            text = env_file.read_text()
            self.assertIn("REDIS_URL=redis://synthetic\n", text)
            self.assertIn("ARTICLES_FREE_FIRST_ARTICLE_ENABLED=true\n", text)
            self.assertEqual(text.count("ARTICLES_FREE_FIRST_ARTICLE_ENABLED="), 1)
            self.assertIn("AUTH_THROTTLE_IP_DEVICE_AUTH_PER_10M=7\n", text)
            self.assertIn(f"ARTICLES_WORKSHOP_WINDOWS={WINDOWS}\n", text)
            self.assertIn("MY_STARTUP_FOUNDER_JOURNEY_V2_ENABLED=true\n", text)
            fixture_review = "ARTICLES_TTHUYNH_FIXTURE_NESTED_REVIEW_ENABLED"
            self.assertIn(f"{fixture_review}=true\n", text)
            self.assertEqual(upsert(fixture_review, "false").returncode, 0)
            self.assertIn(f"{fixture_review}=false\n", env_file.read_text())
            for key, value in JOURNEY_VALUES.items():
                self.assertIn(f"{key}={value}\n", text)
            for key in ("CONTENT_FACTORY_DISCOVERY_RECONCILIATION_SINCE", "CONTENT_FACTORY_NIGHTLY_REFRESH_RECONCILIATION_SINCE"):
                self.assertEqual(upsert(key, "disabled").returncode, 0)
                self.assertIn(f"{key}=disabled\n", env_file.read_text())

    def test_private_advice_provider_rollout_is_closed(self):
        for key, value in (("ARTICLES_RECOVERY_PROVIDERS", "*"),
                           ("ARTICLES_RECOVERY_PROVIDERS", "arbitrary-app"),
                           ("ARTICLES_RECOVERY_DIRECT_PROVIDERS", "claude-duet"),
                           ("ARTICLES_RECOVERY_ORGANIZATIONS", "all"),
                           ("ARTICLES_RECOVERY_ORGANIZATIONS", "1,1")):
            with self.assertRaises(ValueError):
                validate({key: value})

    def test_every_setting_is_read_by_the_backend(self):
        # A misspelt name would install a value nothing reads.
        settings_source = (ROOT / "mlai/settings.py").read_text()
        for key in KEYS:
            self.assertTrue(f"'{key}'" in settings_source or f'"{key}"' in settings_source, key)

    def test_release_validates_early_and_installs_only_set_values(self):
        deploy = (ROOT / "deploy.sh").read_text()
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertLess(deploy.index("python3 scripts/validate_articles_deploy_config.py"),
                        deploy.index("rsync -avz"))
        settings_line = next(line for line in deploy.splitlines() if line.startswith("ARTICLES_DEPLOY_SETTINGS="))
        self.assertEqual(settings_line.split("=", 1)[1].strip('"').split(), list(KEYS))
        for key in KEYS:
            self.assertIn(f"{key}: ${{{{ vars.{key} || '' }}}}", workflow)
            self.assertNotIn(f"secrets.{key}", workflow)
        install = deploy[deploy.index("rsync -avz"):]
        self.assertIn('    if [ -n "${!articles_setting}" ]; then\n'
                      '        install_remote_env_value "$articles_setting" "${!articles_setting}"', install)


    def test_every_founder_switch_can_be_set_by_a_release(self):
        # A switch missing here can only be changed by hand on the host.
        settings_source = (ROOT / "mlai/settings.py").read_text()
        boolean_reads = re.compile(
            r"""_env_is_true\(\s*["']((?:ARTICLES|MY_STARTUP|CONTENT_FACTORY|WEBSITE)_[A-Z0-9_]+)["']"""
            r"""|getenv\(\s*["']((?:ARTICLES|MY_STARTUP|CONTENT_FACTORY|WEBSITE)_[A-Z0-9_]+)["']\s*,\s*["'](?:true|false)["']\s*\)\.lower\(\)""")
        switches = {first or second for first, second in boolean_reads.findall(settings_source)}
        self.assertGreater(len(switches), 50)
        self.assertEqual(sorted(switches - set(FLAG_KEYS)), [])

    def test_only_the_stuck_founder_alert_defaults_on(self):
        settings_source = (ROOT / "mlai/settings.py").read_text()
        self.assertIn("_env_is_true('ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED', True)", settings_source)
        self.assertIn("ARTICLES_FOUNDER_STUCK_ALERTS_ENABLED", FLAG_KEYS)


class StaffConsoleFlagReleaseTests(unittest.TestCase):
    """MY_STARTUP_STAFF_CONSOLE_ENABLED ships only as an explicit operator value.

    It gates the whole existing staff console (every staff_console action and
    route) and the acknowledgement due times of existing founder journey alerts.
    An absent or empty repository variable must leave the host value alone, and
    an explicit true or false must install and be reversible by the next release.
    """

    KEY = "MY_STARTUP_STAFF_CONSOLE_ENABLED"

    def release(self, host_value, variable):
        """Run deploy.sh's own settings loop against a sandbox host .env."""
        deploy = (ROOT / "deploy.sh").read_text()
        settings_line = next(line for line in deploy.splitlines() if line.startswith("ARTICLES_DEPLOY_SETTINGS="))
        def loop_from(text):
            start = text.index("for articles_setting in $ARTICLES_DEPLOY_SETTINGS; do")
            return text[start:text.index("done\n", start) + len("done\n")]
        # The early normalization (absent becomes empty), then the install loop.
        normalize = loop_from(deploy[deploy.index(settings_line):])
        loop = loop_from(deploy[deploy.index("rsync -avz"):])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for name in ("upsert_env_value_from_stdin.sh", "validate_articles_deploy_config.py"):
                shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
            env_file = root / ".env"
            env_file.write_text("REDIS_URL=redis://synthetic\n"
                                + (f"{self.KEY}={host_value}\n" if host_value is not None else ""))
            script = "\n".join([
                "set -euo pipefail",
                settings_line,
                normalize,
                'install_remote_env_value() { printf "%s" "$2" | bash scripts/upsert_env_value_from_stdin.sh "$1"; }',
                loop,
            ])
            environment = {"PATH": os.defpath}
            if variable is not None:
                environment[self.KEY] = variable
            result = subprocess.run(["bash", "-c", script], cwd=root, env=environment,
                                    capture_output=True, text=True, check=False)
            return result, env_file.read_text()

    def test_it_is_wired_like_every_other_operator_switch(self):
        self.assertIn(self.KEY, FLAG_KEYS)
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertIn(f"{self.KEY}: ${{{{ vars.{self.KEY} || '' }}}}", workflow)
        self.assertNotIn(f"secrets.{self.KEY}", workflow)
        self.assertEqual((ROOT / "scripts/upsert_env_value_from_stdin.sh").read_text().count(f"|{self.KEY}|"), 2)

    def test_an_absent_or_empty_variable_keeps_the_host_value(self):
        for host in ("false", "true", None):
            for variable in (None, ""):
                with self.subTest(host=host, variable=variable):
                    result, text = self.release(host, variable)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if host is None:
                        self.assertNotIn(self.KEY, text, "nothing is activated by inheritance")
                    else:
                        self.assertEqual(text.count(f"{self.KEY}="), 1)
                        self.assertIn(f"{self.KEY}={host}\n", text)

    def test_an_explicit_value_installs_and_false_rolls_it_back(self):
        result, text = self.release("false", "true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{self.KEY}=true\n", text)
        result, text = self.release("true", "false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{self.KEY}=false\n", text)
        self.assertEqual(text.count(f"{self.KEY}="), 1)
        self.assertIn("REDIS_URL=redis://synthetic\n", text)

    def test_anything_but_true_or_false_is_refused_and_the_host_is_untouched(self):
        for variable in ("1", "yes", "TRUE", "on", "true\nINJECTED=1"):
            with self.subTest(variable=variable):
                result, text = self.release("false", variable)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{self.KEY}=false\n", text)
                self.assertNotIn("INJECTED", text)
        with self.assertRaises(ValueError):
            validate_single(self.KEY, "1")


if __name__ == "__main__":
    unittest.main()
