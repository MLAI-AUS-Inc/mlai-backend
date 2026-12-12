import json
import os
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
VALID_BINDINGS = (
    '{"T05N9C1QSJC:C0BS0J2Q3M1":{'
    '"display_name":"MLAI_TECH Todo",'
    '"team_name":"MLAI_TECH",'
    '"state_name":"Todo",'
    '"linear_team_id":"def24f5e-2990-4e28-9e06-e89db4a09f9f",'
    '"linear_state_id":"f3591a1e-f7a2-4514-9280-000d43ea60e5"}}'
)


class LinearDeploymentWiringTests(unittest.TestCase):
    @staticmethod
    def validator_environment(**overrides):
        return {
            "LINEAR_API_KEY": "linear-test-key-at-least-32-characters",
            "LINEAR_MEETING_REQUIRED_TEAM_KEYS": "TECH,STU,MLA",
            "LINEAR_VERIFY_TEAM_ACCESS": "false",
            "LINEAR_CHANNEL_ISSUE_BINDINGS_JSON": VALID_BINDINGS,
            "LINEAR_CHANNEL_ISSUE_MAX_COMMENTS": "250",
            **overrides,
        }

    def validator_result(self, **overrides):
        environment = {
            **os.environ,
            **self.validator_environment(**overrides),
        }
        return subprocess.run(
            ["python3", "scripts/validate_linear_channel_issue_deploy_config.py"],
            cwd=REPO_ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_validator_accepts_production_binding(self):
        result = self.validator_result()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_validator_rejects_invalid_binding_and_comment_limit(self):
        invalid_binding = self.validator_result(
            LINEAR_CHANNEL_ISSUE_BINDINGS_JSON='{"not-a-slack-binding": {}}'
        )
        self.assertNotEqual(invalid_binding.returncode, 0)

        invalid_limit = self.validator_result(LINEAR_CHANNEL_ISSUE_MAX_COMMENTS="0")
        self.assertNotEqual(invalid_limit.returncode, 0)

    def test_validator_uses_reader_key_when_writes_enabled(self):
        enabled = self.validator_result(LINEAR_CHANNEL_ISSUE_WRITES_ENABLED="true")
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        whitespace_reader = self.validator_result(LINEAR_API_KEY=" " * 40)
        self.assertNotEqual(whitespace_reader.returncode, 0)

    def test_validator_rejects_invalid_team_keys(self):
        invalid_team_keys = self.validator_result(
            LINEAR_MEETING_REQUIRED_TEAM_KEYS="TECH,Studio Team"
        )
        self.assertNotEqual(invalid_team_keys.returncode, 0)

    def test_validator_live_check_accepts_complete_team_catalogue(self):
        payload = {
            "data": {
                "teams": {
                    "nodes": [{"key": "TECH"}, {"key": "STU"}, {"key": "MLA"}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        with patch.dict(
            os.environ,
            self.validator_environment(LINEAR_VERIFY_TEAM_ACCESS="true"),
            clear=True,
        ), patch("urllib.request.urlopen", return_value=FakeResponse()):
            runpy.run_path(
                str(REPO_ROOT / "scripts/validate_linear_channel_issue_deploy_config.py")
            )

    def test_validator_live_check_rejects_team_scoped_key(self):
        payload = {
            "data": {
                "teams": {
                    "nodes": [{"key": "TECH"}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        with patch.dict(
            os.environ,
            self.validator_environment(LINEAR_VERIFY_TEAM_ACCESS="true"),
            clear=True,
        ), patch("urllib.request.urlopen", return_value=FakeResponse()), self.assertRaisesRegex(
            SystemExit,
            "cannot access required Linear teams: MLA, STU",
        ):
            runpy.run_path(
                str(REPO_ROOT / "scripts/validate_linear_channel_issue_deploy_config.py")
            )

    def test_workflow_passes_github_settings_to_deploy_script(self):
        workflow = (REPO_ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertIn("LINEAR_API_KEY: ${{ secrets.LINEAR_API_KEY }}", workflow)
        self.assertNotIn("LINEAR_WRITE_API_KEY", workflow)
        self.assertIn(
            "LINEAR_MEETING_REQUIRED_TEAM_KEYS: ${{ vars.LINEAR_MEETING_REQUIRED_TEAM_KEYS || 'TECH,STU,MLA' }}",
            workflow,
        )
        self.assertIn('LINEAR_VERIFY_TEAM_ACCESS: "true"', workflow)
        self.assertIn(
            "LINEAR_CHANNEL_ISSUE_BINDINGS_JSON: ${{ vars.LINEAR_CHANNEL_ISSUE_BINDINGS_JSON }}",
            workflow,
        )
        self.assertIn(
            "LINEAR_CHANNEL_ISSUE_MAX_COMMENTS: ${{ vars.LINEAR_CHANNEL_ISSUE_MAX_COMMENTS || '250' }}",
            workflow,
        )
        self.assertIn(
            "LINEAR_CHANNEL_ISSUE_WRITES_ENABLED: ${{ vars.LINEAR_CHANNEL_ISSUE_WRITES_ENABLED || 'false' }}",
            workflow,
        )
        self.assertIn("python scripts/validate_linear_channel_issue_deploy_config.py", workflow)

    def test_deploy_installs_all_linear_values_via_stdin_helpers(self):
        deploy = (REPO_ROOT / "deploy.sh").read_text()
        self.assertIn('install_remote_env_secret LINEAR_API_KEY "$LINEAR_API_KEY"', deploy)
        self.assertNotIn("LINEAR_WRITE_API_KEY", deploy)
        self.assertIn(
            'install_remote_env_value LINEAR_MEETING_REQUIRED_TEAM_KEYS "$LINEAR_MEETING_REQUIRED_TEAM_KEYS"',
            deploy,
        )
        self.assertIn(
            'install_remote_env_value LINEAR_CHANNEL_ISSUE_BINDINGS_JSON "$LINEAR_CHANNEL_ISSUE_BINDINGS_JSON"',
            deploy,
        )
        self.assertIn(
            'install_remote_env_value LINEAR_CHANNEL_ISSUE_MAX_COMMENTS "$LINEAR_CHANNEL_ISSUE_MAX_COMMENTS"',
            deploy,
        )
        self.assertIn('1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn])', deploy)
        self.assertIn(
            'install_remote_env_value LINEAR_CHANNEL_ISSUE_WRITES_ENABLED "$linear_channel_writes_enabled_normalized"',
            deploy,
        )

    def test_managed_value_helper_updates_env_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for script_name in (
                "upsert_env_value_from_stdin.sh",
                "validate_linear_channel_issue_deploy_config.py",
            ):
                shutil.copy(REPO_ROOT / "scripts" / script_name, root / "scripts" / script_name)
            (root / ".env").write_text("KEEP_ME=yes\nLINEAR_CHANNEL_ISSUE_BINDINGS_JSON=old\n")

            subprocess.run(
                ["bash", "scripts/upsert_env_value_from_stdin.sh", "LINEAR_CHANNEL_ISSUE_BINDINGS_JSON"],
                cwd=root,
                input=VALID_BINDINGS,
                text=True,
                check=True,
                capture_output=True,
            )

            env_lines = (root / ".env").read_text().splitlines()
            self.assertIn("KEEP_ME=yes", env_lines)
            self.assertEqual(
                [line for line in env_lines if line.startswith("LINEAR_CHANNEL_ISSUE_BINDINGS_JSON=")],
                [f"LINEAR_CHANNEL_ISSUE_BINDINGS_JSON={VALID_BINDINGS}"],
            )

    def test_secret_helper_accepts_linear_key_and_redacts_it(self):
        secret = "linear-test-key-at-least-32-characters"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            shutil.copy(
                REPO_ROOT / "scripts" / "upsert_env_secret_from_stdin.sh",
                root / "scripts" / "upsert_env_secret_from_stdin.sh",
            )

            result = subprocess.run(
                ["bash", "scripts/upsert_env_secret_from_stdin.sh", "LINEAR_API_KEY"],
                cwd=root,
                input=secret,
                text=True,
                check=False,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(secret, result.stdout + result.stderr)
            self.assertEqual((root / ".env").read_text(), f"LINEAR_API_KEY={secret}\n")

    def test_secret_helper_accepts_every_deployment_secret(self):
        import re

        keys = set(re.findall(r"^\s*install_remote_env_secret ([A-Z_]+)", (REPO_ROOT / "deploy.sh").read_text(), re.MULTILINE))
        for key in sorted(keys):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scripts").mkdir()
                shutil.copy(REPO_ROOT / "scripts/upsert_env_secret_from_stdin.sh", root / "scripts")
                shutil.copy(REPO_ROOT / "scripts/validate_native_agent_deploy_config.py", root / "scripts")
                (root / ".env").write_text("KEEP_ME=yes\n")
                secret = "test-service-credential-at-least-32-characters"
                result = subprocess.run(
                    ["bash", "scripts/upsert_env_secret_from_stdin.sh", key],
                    cwd=root, input=secret, text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(secret, result.stdout + result.stderr)
                self.assertEqual((root / ".env").read_text(), f"KEEP_ME=yes\n{key}={secret}\n")
                self.assertEqual((root / ".env").stat().st_mode & 0o777, 0o600)

    def test_managed_value_helper_accepts_every_deployment_key(self):
        import re

        values = {
            "MESSAGE_SYNC_ENABLED": "false",
            "MESSAGE_SYNC_RECENT_HISTORY_ENABLED": "false",
            "MESSAGE_SYNC_QUIET_HEAD_BACKOFF_ENABLED": "false",
            "MESSAGE_SYNC_OPEN_PRIORITY_ENABLED": "true",
            "MESSAGE_SYNC_UNREAD_PREFETCH_ENABLED": "false",
            "MESSAGE_SYNC_UNREAD_PREFETCH_PER_HOUR": "6",
            "MESSAGE_SYNC_DEVICE_FANOUT_BATCH": "0",
            "MESSAGE_SYNC_TARGETED_STAGED_ROUTING": "false",
            "COMMUNITY_BRIDGE_DEPENDENCY_VERDICTS_ENABLED": "false",
            "SLACK_MEMBER_CHANNEL_ALLOWED_IDS": "",
            "SLACK_VOICE_UPLOAD_CHANNELS": "CVOICE1",
            "SLACK_AGENT_BOTS_ENABLED": "false",
            "SLACK_AGENT_BOTS": '[{"workspace_id": "TTEST", "bot_user_id": "UDOT", "owner_user_id": 7, "name": "Maek"}]',
            "SLACK_OWNER_INVENTORY_ENABLED": "false",
            "MESSAGE_SYNC_SLACK_APP_ID": "ATEST",
            "MESSAGE_SYNC_SLACK_USER_APP_ID": "APRIVATE",
            "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID": "TTEST",
            "MESSAGE_SYNC_SLACK_DISTRIBUTION": "internal",
            "LINEAR_MEETING_REQUIRED_TEAM_KEYS": "TECH,STU,MLA",
            "LINEAR_CHANNEL_ISSUE_BINDINGS_JSON": VALID_BINDINGS,
            "LINEAR_CHANNEL_ISSUE_MAX_COMMENTS": "250",
            "LINEAR_CHANNEL_ISSUE_WRITES_ENABLED": "false",
            "MLAI_MCP_ENABLED": "false",
            "MLAI_MCP_COMMUNITY_ENABLED": "false",
            "MLAI_MCP_CATCH_UP_ENABLED": "false",
            "VALLEY_MCP_ENABLED": "false",
            "VALLEY_MCP_UNIFIED_ALIAS_ENABLED": "false",
            "VALLEY_MCP_PUBLIC_BASE_URL": "https://api.mlai.au",
            "VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN": "synthetic-public-proof-123456",
            "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED": "true",
            "WEBSITE_CONNECTION_WRITE_MODE": "disabled",
            "WEBSITE_CONNECTION_CANARY_DOMAINS": "",
            "APPROVED_MIGRATION_PLAN_SHA256": "a" * 64,
            "MLAI_ARCADE_SPONSOR_VERIFICATION_ENABLED": "false",
            "MLAI_ARCADE_WELCOME_TRACKING_ENABLED": "true",
            "MLAI_ARCADE_WELCOME_SHADOW": "true",
            "MLAI_ARCADE_WELCOME_PERCENT": "25",
            "ROO_POINTS_LEVEL_UP_ENABLED": "false",
            "ROO_POINTS_NATIVE_ACTIVE_FROM": "",
            "MENTOR_INTRODUCTIONS_ENABLED": "true",
            "MENTOR_INTRO_OWNER_IDS": "17,23",
            "MENTOR_INTRO_VIEWER_IDS": "none",
            "MENTOR_INTRO_WORKER_DRAIN": "false",
            "COMMUNITY_CHAT_BOOST_RECAPS_ENABLED": "true",
            "COMMUNITY_CHAT_BOOST_VERIFICATION_ENABLED": "true",
            "COMMUNITY_CHAT_BOOST_VERIFY_FROM": "1800000000",
            "BOOST_MODERATION_ALERT_SLACK_CHANNEL_ID": "CPRIVATE123",
            "COMMUNITY_CHAT_VOLUNTEER_GATES_ENABLED": "true",
            "COMMUNITY_CHAT_VOLUNTEER_RELAY_PROGRESS_ENABLED": "true",
            "POINTS_SUPER_ADMIN_SLACK_ID": "U05QPB483K9",
            "POINTS_SUPER_ADMIN_SLACK_TEAM_ID": "TPROD",
            "SYSTEM_EMAIL_RESEND_MESSAGES": "article_review_ready,monthly_update_7d",
        }
        keys = set(re.findall(r"^\s*install_remote_env_value ([A-Z0-9_]+)", (REPO_ROOT / "deploy.sh").read_text(), re.MULTILINE))
        self.assertEqual(keys, set(values))
        for key, value in values.items():
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scripts").mkdir()
                for name in ("upsert_env_value_from_stdin.sh", "validate_linear_channel_issue_deploy_config.py",
                             "validate_valley_mcp_deploy_config.py", "validate_website_deploy_config.py",
                             "validate_message_sync_deploy_config.py",
                             "validate_slack_agent_bots_config.py"):
                    shutil.copy(REPO_ROOT / "scripts" / name, root / "scripts")
                (root / ".env").write_text("KEEP_ME=yes\n")
                result = subprocess.run(
                    ["bash", "scripts/upsert_env_value_from_stdin.sh", key],
                    cwd=root, input=value, text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((root / ".env").read_text(), f"KEEP_ME=yes\n{key}={value}\n")
                self.assertEqual((root / ".env").stat().st_mode & 0o777, 0o600)


    def test_managed_value_helper_bounds_public_channel_cohort_before_env_write(self):
        key = "SLACK_MEMBER_CHANNEL_ALLOWED_IDS"
        max_ids = ",".join(["C" + "A" * 23] * 1000)
        cases = [
            ("", True), ("CAA", True), ("C0CAPNW3QLT", True),
            (" CAA,\tCBB ", True), ("CAA,CAA", True),
            (max_ids, True), (" " + max_ids, True),
            ("  " + max_ids, False), (",".join(["CAA"] * 1001), False),
            ("C1", False), ("C" + "A" * 24, False),
            ("DAA", False), ("GAA", False), ("TAA", False), ("Caa", False),
            ("CAA,", False), (",CAA", False), ("CAA,,CBB", False),
            (" \t", False), ("CAA\n", False), ("CAA\r", False),
            ("CAA\x00", False), ("CAA\x0b", False), ("CAA\x0c", False),
            ("CAA\x1b", False), ("CAA\u0085", False),
            ("CAA;unexpected", False), ("$(unexpected)", False),
        ]
        for index, (value, accepted) in enumerate(cases):
            with self.subTest(case=index, accepted=accepted), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scripts").mkdir()
                for name in ("upsert_env_value_from_stdin.sh", "validate_message_sync_deploy_config.py"):
                    shutil.copy(REPO_ROOT / "scripts" / name, root / "scripts")
                before = "KEEP_ME=yes\nSLACK_MEMBER_CHANNEL_ALLOWED_IDS=COLD\n"
                (root / ".env").write_text(before)
                result = subprocess.run(
                    ["bash", "scripts/upsert_env_value_from_stdin.sh", key],
                    cwd=root, input=value, text=True, capture_output=True,
                    env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"},
                )
                if accepted:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((root / ".env").read_text(), f"KEEP_ME=yes\n{key}={value}\n")
                    self.assertEqual((root / ".env").stat().st_mode & 0o777, 0o600)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual((root / ".env").read_text(), before)
                self.assertEqual(list(root.glob(".env.managed-value.*")), [])

    def test_deployment_probe_does_not_consume_remote_script_stdin(self):
        deploy = (REPO_ROOT / "deploy.sh").read_text()
        line = next(line for line in deploy.splitlines() if line.strip().startswith("running_release="))
        line = line.replace("\\$", "$")
        # Docker eagerly reads stdin even though its release probe does not.
        script = "docker() { cat >/dev/null; printf synthetic-release; };\n" + line + "\nprintf 'REMAINDER_EXECUTED'\n"
        result = subprocess.run(["bash"], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REMAINDER_EXECUTED", result.stdout)
        self.assertIn("Production release verification failed", deploy)

    def test_managed_value_helper_rejects_multiline_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            shutil.copy(
                REPO_ROOT / "scripts" / "upsert_env_value_from_stdin.sh",
                root / "scripts" / "upsert_env_value_from_stdin.sh",
            )

            result = subprocess.run(
                ["bash", "scripts/upsert_env_value_from_stdin.sh", "LINEAR_CHANNEL_ISSUE_MAX_COMMENTS"],
                cwd=root,
                input="250\nunexpected",
                text=True,
                check=False,
                capture_output=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / ".env").exists())


if __name__ == "__main__":
    unittest.main()
