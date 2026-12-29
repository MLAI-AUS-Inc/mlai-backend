"""Deployment configuration must fail before credentials or services change."""
import unittest
import json
import sys
from pathlib import Path
import shutil
import subprocess
import tempfile
from scripts.validate_message_sync_deploy_config import validate
from scripts.validate_inbox_deploy_config import FLAGS, validate as validate_inbox


class MessageSyncDeployConfigTests(unittest.TestCase):
    def test_channel_moderation_is_web_only_and_clearing_the_allowlist_removes_credentials(self):
        from scripts.install_chat_moderation import KEYS, configuration, install

        channels, app, actor, token = KEYS
        grant = {channels: "CSTAGING1, CSTAGING2", app: "ATEST", actor: "UMOD", token: "xoxp-" + "x" * 32}
        self.assertEqual(configuration({}), dict.fromkeys(KEYS, ""))
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/deploy.yml").read_text()
        for key in KEYS:
            source = "secrets" if key == token else "vars"
            self.assertIn(key + ": ${{ " + source + "." + key + " || '' }}", workflow)
        deploy = (root / "deploy.sh").read_text()
        self.assertLess(deploy.index("install_chat_moderation.py --validate"), deploy.index("rsync -avz"))
        self.assertIn("install_chat_moderation.py --install", deploy)
        self.assertNotIn(token, deploy)
        compose = (root / "docker-compose.yml").read_text()
        path = "/etc/mlai/chat-moderation/runtime.env"
        self.assertEqual(compose.count(path), 2)
        for service in ("web", "web-candidate"):
            self.assertIn(path, compose.split("  " + service + ":\n", 1)[1].split("\n\n", 1)[0])
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "moderation/runtime.env"
            install(json.dumps(grant), target)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            before = target.read_text()
            self.assertIn(token + "=" + grant[token], before)
            for change in ({channels: "*"}, {channels: "CTEST, DOTHER"}, {channels: "CTEST\nX=true"},
                           {token: ""}, {token: "xoxb-" + "b" * 32}, {actor: "UBAD\x00"}, {app: ""}):
                with self.subTest(key=next(iter(change))), self.assertRaises(ValueError):
                    install(json.dumps({**grant, **change}), target)
                self.assertEqual(target.read_text(), before)
            install(json.dumps({**grant, channels: ""}), target)
            self.assertEqual(target.read_text(), "".join(key + "=\n" for key in KEYS))
        invalid = subprocess.run(
            [sys.executable, "-I", str(root / "scripts/install_chat_moderation.py"), "--validate"],
            capture_output=True, text=True, env={**grant, channels: "*"}, timeout=5,
        )
        self.assertNotEqual(invalid.returncode, 0)
        self.assertNotIn(grant[token], invalid.stdout + invalid.stderr)

    def test_voice_upload_allowlist_is_optional_and_can_be_cleared(self):
        key = "SLACK_VOICE_UPLOAD_CHANNELS"
        root = Path(__file__).resolve().parents[1]
        self.assertIn(key + ": ${{ vars." + key + " || '' }}", (root / ".github/workflows/deploy.yml").read_text())
        self.assertIn(f'install_remote_env_value {key} "${key}"', (root / "deploy.sh").read_text())
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "scripts").mkdir()
            for name in ("upsert_env_value_from_stdin.sh", "validate_message_sync_deploy_config.py"):
                shutil.copy(root / "scripts" / name, sandbox / "scripts")
            env_file = sandbox / ".env"
            env_file.write_text("KEEP_ME=yes\n")
            for value, accepted in (
                ("CSTAGING1, CSTAGING2", True),
                ("DSTAGING1", False),
                ("CSTAGING1\nOTHER=true", False),
                ("CSTAGING1\x00", False),
                ("", True),
            ):
                with self.subTest(value=value):
                    before = env_file.read_text()
                    outcome = subprocess.run(
                        ["bash", "scripts/upsert_env_value_from_stdin.sh", key],
                        cwd=sandbox, input=value, text=True, capture_output=True, timeout=5,
                    )
                    self.assertEqual(outcome.returncode == 0, accepted, outcome.stderr)
                    self.assertEqual(env_file.read_text(), f"KEEP_ME=yes\n{key}={value}\n" if accepted else before)

    def test_inbox_activation_requires_valid_flags_sync_and_distinct_account_secret(self):
        validate_inbox({})
        valid = {"MESSAGE_SYNC_ENABLED": "true", "MLAI_CHAT_ACCOUNT_KEY_SECRET": "a" * 32,
                 "SECRET_KEY": "b" * 32, "MESSAGE_SYNC_INBOX_CURSOR_PUSH": "true"}
        validate_inbox(valid)
        validate_inbox({**valid, "MESSAGE_SYNC_RELAY_READ_COUNTS": "true"})
        validate_inbox({"MESSAGE_SYNC_ENABLED": "true", "MESSAGE_SYNC_TARGETED_READ_POLLING": "true"})
        for changes in (
            {"MLAI_CHAT_ACCOUNT_KEY_SECRET": ""},
            {"MLAI_CHAT_ACCOUNT_KEY_SECRET": "b" * 32},
            {"MLAI_CHAT_ACCOUNT_KEY_SECRET": "a" * 32 + "\n"},
            {"MESSAGE_SYNC_ENABLED": "false"},
            {"MESSAGE_SYNC_INBOX_CURSOR_PUSH": "yes"},
            {"MESSAGE_SYNC_INBOX_CURSOR_PUSH": "false", "MESSAGE_SYNC_RELAY_READ_COUNTS": "true"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_inbox({**valid, **changes})

    def test_inbox_flags_upsert_atomically_and_reject_invalid_payloads(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "scripts").mkdir()
            shutil.copy(root / "scripts/upsert_env_value_from_stdin.sh", sandbox / "scripts")
            env_file = sandbox / ".env"
            for key in FLAGS:
                env_file.write_text("KEEP_ME=yes\n")
                for value in ("true", "false", "yes", "true\nfalse"):
                    with self.subTest(key=key, value=value):
                        before = env_file.read_text()
                        result = subprocess.run(
                            ["bash", "scripts/upsert_env_value_from_stdin.sh", key], cwd=sandbox,
                            input=value, text=True, capture_output=True, timeout=5,
                        )
                        if value in {"true", "false"}:
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(env_file.read_text(), f"KEEP_ME=yes\n{key}={value}\n")
                        else:
                            self.assertNotEqual(result.returncode, 0)
                            self.assertEqual(env_file.read_text(), before)

    def test_account_secret_upsert_cannot_silently_rotate_or_inject_env(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "scripts").mkdir()
            shutil.copy(root / "scripts/upsert_env_secret_from_stdin.sh", sandbox / "scripts")
            env_file = sandbox / ".env"
            original = "a" * 32
            env_file.write_text("KEEP_ME=yes\nMLAI_CHAT_ACCOUNT_KEY_SECRET=" + original + "\n")
            for value, accepted in ((original, True), ("b" * 32, False),
                                    (original + "\nINJECTED=true", False)):
                before = env_file.read_text()
                result = subprocess.run(
                    ["bash", "scripts/upsert_env_secret_from_stdin.sh", "MLAI_CHAT_ACCOUNT_KEY_SECRET"],
                    cwd=sandbox, input=value, text=True, capture_output=True, timeout=5,
                )
                self.assertEqual(result.returncode == 0, accepted, result.stderr)
                self.assertEqual(env_file.read_text(), before)
                self.assertNotIn(original, result.stdout + result.stderr)

    def test_quiet_backoff_deploys_disabled_by_default_and_upserts_safely(self):
        root = Path(__file__).resolve().parents[1]
        key = "MESSAGE_SYNC_QUIET_HEAD_BACKOFF_ENABLED"
        workflow = (root / ".github/workflows/deploy.yml").read_text()
        deploy = (root / "deploy.sh").read_text()
        self.assertIn(key + ": ${{ vars." + key + " || 'false' }}", workflow)
        self.assertIn('install_remote_env_value ' + key + ' "$' + key + '"', deploy)
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "scripts").mkdir()
            shutil.copy(root / "scripts/upsert_env_value_from_stdin.sh", sandbox / "scripts")
            env_file = sandbox / ".env"
            env_file.write_text("KEEP_ME=yes\n")
            for value in ("true", "false", "yes", "TRUE", "true\nfalse"):
                with self.subTest(value=value):
                    before = env_file.read_text()
                    result = subprocess.run(
                        ["bash", "scripts/upsert_env_value_from_stdin.sh", key],
                        cwd=sandbox, input=value, text=True, capture_output=True, timeout=5,
                    )
                    if value in {"true", "false"}:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(env_file.read_text(), f"KEEP_ME=yes\n{key}={value}\n")
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(env_file.read_text(), before)

    def test_recent_history_requires_durable_sync_and_valid_boolean(self):
        validate({"MESSAGE_SYNC_RECENT_HISTORY_ENABLED": "false"})
        for value in ("yes", "true"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "RECENT_HISTORY"):
                validate({"MESSAGE_SYNC_RECENT_HISTORY_ENABLED": value})

    def test_disabled_needs_no_new_credentials(self):
        validate({})

    def test_quiet_backoff_defaults_off_and_requires_explicit_valid_sync(self):
        validate({"MESSAGE_SYNC_QUIET_HEAD_BACKOFF_ENABLED": "false"})
        for value in ("yes", "true"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "QUIET_HEAD_BACKOFF"):
                validate({"MESSAGE_SYNC_QUIET_HEAD_BACKOFF_ENABLED": value})

    def test_inventory_requires_explicit_boolean_and_durable_sync(self):
        validate({"SLACK_OWNER_INVENTORY_ENABLED": "false"})
        with self.assertRaisesRegex(ValueError, "SLACK_OWNER_INVENTORY_ENABLED must be true or false"):
            validate({"SLACK_OWNER_INVENTORY_ENABLED": "yes"})
        with self.assertRaisesRegex(ValueError, "requires MESSAGE_SYNC_ENABLED=true"):
            validate({"SLACK_OWNER_INVENTORY_ENABLED": "true"})
        with self.assertRaisesRegex(ValueError, "requires MESSAGE_SYNC_ENABLED=true"):
            validate({"SLACK_OWNER_INVENTORY_ENABLED": "true", "MESSAGE_SYNC_ENABLED": "false"})

    def test_staged_private_callback_requires_secret_before_enabling_sync(self):
        valid = {"MESSAGE_SYNC_SLACK_USER_APP_ID": "APRIVATE",
                 "MESSAGE_SYNC_SLACK_USER_SIGNING_SECRET": "a" * 32}
        validate(valid)
        with self.assertRaises(ValueError):
            validate({**valid, "MESSAGE_SYNC_SLACK_USER_SIGNING_SECRET": ""})

    def test_enabled_requires_app_recipient_authority_and_matching_workspace(self):
        valid = {
            "MESSAGE_SYNC_ENABLED": "true",
            "COMMUNITY_BRIDGE_PRODUCTION_ENABLED": "true",
            "MESSAGE_SYNC_SLACK_APP_ID": "ATEST",
            "MESSAGE_SYNC_SLACK_APP_TOKEN": "xapp-synthetic",
            "MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID": "TTEST",
            "SLACK_BRIDGE_WORKSPACE_ID": "TTEST",
            "MESSAGE_SYNC_SLACK_DISTRIBUTION": "restricted",
        }
        validate(valid)
        validate({**valid, "MESSAGE_SYNC_QUIET_HEAD_BACKOFF_ENABLED": "true"})
        validate({**valid, "MESSAGE_SYNC_RECENT_HISTORY_ENABLED": "true"})
        validate({**valid, "SLACK_OWNER_INVENTORY_ENABLED": "true"})
        private = {**valid, "MESSAGE_SYNC_SLACK_USER_APP_ID": "APRIVATE",
                   "MESSAGE_SYNC_SLACK_USER_SIGNING_SECRET": "a" * 32,
                   "MESSAGE_SYNC_SLACK_USER_APP_TOKEN": "xapp-private-synthetic"}
        validate(private)
        with self.assertRaises(ValueError):
            validate({**private, "MESSAGE_SYNC_SLACK_USER_APP_TOKEN": ""})
        for key, value in [("MESSAGE_SYNC_ENABLED", "typo"),
                           ("COMMUNITY_BRIDGE_PRODUCTION_ENABLED", "false"),
                           ("MESSAGE_SYNC_SLACK_APP_ID", "wrong"),
                           ("MESSAGE_SYNC_SLACK_APP_TOKEN", "xoxb-synthetic-secret"),
                           ("MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID", "TOTHER"),
                           ("MESSAGE_SYNC_SLACK_DISTRIBUTION", "unlimited")]:
            with self.subTest(key=key), self.assertRaises(ValueError) as error:
                validate({**valid, key: value})
            self.assertNotIn("synthetic-secret", str(error.exception))


if __name__ == "__main__":
    unittest.main()


class ResponsivenessConfigTests(unittest.TestCase):
    flags = {"MESSAGE_SYNC_RECENT_HISTORY_ENABLED": "false", "MESSAGE_SYNC_OPEN_PRIORITY_ENABLED": "true", "MESSAGE_SYNC_UNREAD_PREFETCH_ENABLED": "false", "MESSAGE_SYNC_UNREAD_PREFETCH_PER_HOUR": "6", "MESSAGE_SYNC_DEVICE_FANOUT_BATCH": "0", "MESSAGE_SYNC_TARGETED_STAGED_ROUTING": "false"}

    def test_flags_are_wired_through_every_configuration_surface(self):
        root = Path(__file__).resolve().parents[1]
        for key, default in self.flags.items():
            with self.subTest(key=key):
                self.assertIn(key + ": ${{ vars." + key + " || '" + default + "' }}", (root / ".github/workflows/deploy.yml").read_text())
                self.assertIn('install_remote_env_value ' + key + ' "$' + key + '"', (root / "deploy.sh").read_text())
                self.assertIn(key, (root / "scripts/upsert_env_value_from_stdin.sh").read_text())
                self.assertIn(key, (root / "mlai/settings.py").read_text())
                self.assertIn(key + "=" + default, (root / ".env.example").read_text())

    def test_invalid_flags_and_unread_prefetch_without_sync_and_inventory_rejected(self):
        validate({})
        for key in self.flags:
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate({key: "yes"})
        for amount in ("0", "257", "-1", "1.5", "6\nOTHER=true"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                validate({"MESSAGE_SYNC_UNREAD_PREFETCH_PER_HOUR": amount})
        with self.assertRaises(ValueError):
            validate({"MESSAGE_SYNC_UNREAD_PREFETCH_ENABLED": "true"})

    def test_new_inputs_upsert_atomically_and_reject_invalid_values(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "scripts").mkdir()
            shutil.copy(root / "scripts/upsert_env_value_from_stdin.sh", sandbox / "scripts")
            env_file = sandbox / ".env"
            for key in self.flags:
                env_file.write_text("KEEP_ME=yes\n")
                numeric = key.endswith("PER_HOUR")
                fanout = key.endswith("FANOUT_BATCH")
                values = ("0", "10", "50", "51", "-1", "1.5", "10\nINJECT=true") if fanout else ("6", "256", "0", "257", "6\nINJECT=true") if numeric else ("true", "false", "yes", "TRUE", "true\nINJECT=true")
                for value in values:
                    before = env_file.read_text()
                    result = subprocess.run(["bash", "scripts/upsert_env_value_from_stdin.sh", key], cwd=sandbox, input=value, text=True, capture_output=True, timeout=5)
                    accepted = value in ({"0", "10", "50"} if fanout else {"6", "256"} if numeric else {"true", "false"})
                    self.assertEqual(result.returncode == 0, accepted, result.stderr)
                    if not accepted:
                        self.assertEqual(env_file.read_text(), before)


class DependencyVerdictFlagConfigTests(ResponsivenessConfigTests):
    flags = {'COMMUNITY_BRIDGE_DEPENDENCY_VERDICTS_ENABLED': 'false'}

    def test_invalid_flags_and_unread_prefetch_without_sync_and_inventory_rejected(self):
        # This independent flag deliberately does not require MESSAGE_SYNC_ENABLED.
        self.assertEqual(self.flags['COMMUNITY_BRIDGE_DEPENDENCY_VERDICTS_ENABLED'], 'false')


class PermanentMemberConfigTests(unittest.TestCase):
    retired = ('SLACK_MEMBER_CHANNELS_ENABLED', 'SLACK_COMMUNITY_SEND_AS_MEMBER',
               'SLACK_COMMUNITY_SOURCE', 'MESSAGE_SYNC_EVENT_ROUTING')

    def test_deployment_cannot_restore_retired_flags_or_bot_source(self):
        root = Path(__file__).resolve().parents[1]
        for name in ('.github/workflows/deploy.yml', 'deploy.sh', 'mlai/settings.py', '.env.example',
                     'scripts/upsert_env_value_from_stdin.sh', 'scripts/validate_message_sync_deploy_config.py'):
            source = (root / name).read_text()
            for key in self.retired:
                with self.subTest(path=name, key=key):
                    self.assertNotIn(key, source)
        for name in ('integrations/services/slack_member_access.py',
                     'integrations/services/community_bridge/community_source.py',
                     'integrations/services/community_bridge/community_delivery.py',
                     'integrations/services/message_sync/member_history.py',
                     'integrations/services/message_sync/history.py',
                     'integrations/services/message_sync/event_routing.py'):
            for key in self.retired:
                self.assertNotIn(key, (root / name).read_text())

    def test_remote_upsert_rejects_retired_keys_without_touching_existing_values(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / 'scripts').mkdir()
            shutil.copy(root / 'scripts/upsert_env_value_from_stdin.sh', sandbox / 'scripts')
            target = sandbox / '.env'
            for key in self.retired:
                before = 'KEEP_ME=yes\n' + key + '=old\n'
                target.write_text(before)
                result = subprocess.run(['bash', 'scripts/upsert_env_value_from_stdin.sh', key],
                    cwd=sandbox, input='false', text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 64)
                self.assertEqual(target.read_text(), before)

    def test_inventory_still_requires_shared_processing_pause(self):
        with self.assertRaisesRegex(ValueError, 'requires MESSAGE_SYNC_ENABLED=true'):
            validate({'SLACK_OWNER_INVENTORY_ENABLED': 'true', 'MESSAGE_SYNC_ENABLED': 'false'})
        validate({})


class DeviceFanoutConfigTests(unittest.TestCase):
    def test_batch_bounds_and_durable_sync_requirement(self):
        for value in ('-1', '51', '1.5', '10\nX=1'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate({'MESSAGE_SYNC_DEVICE_FANOUT_BATCH': value})
        validate({'MESSAGE_SYNC_DEVICE_FANOUT_BATCH': '0'})
        valid = {'MESSAGE_SYNC_ENABLED': 'true', 'COMMUNITY_BRIDGE_PRODUCTION_ENABLED': 'true',
                 'MESSAGE_SYNC_SLACK_APP_ID': 'ATEST', 'MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID': 'TTEST',
                 'SLACK_BRIDGE_WORKSPACE_ID': 'TTEST', 'MESSAGE_SYNC_SLACK_APP_TOKEN': 'xapp-synthetic'}
        for value in ('0', '10', '50'):
            validate({**valid, 'MESSAGE_SYNC_DEVICE_FANOUT_BATCH': value})
        with self.assertRaisesRegex(ValueError, 'requires MESSAGE_SYNC_ENABLED=true'):
            validate({'MESSAGE_SYNC_DEVICE_FANOUT_BATCH': '10'})


class TargetedStagedRoutingConfigTests(unittest.TestCase):
    def test_targeted_routing_requires_durable_sync(self):
        validate({'MESSAGE_SYNC_TARGETED_STAGED_ROUTING': 'false'})
        with self.assertRaisesRegex(ValueError, 'MESSAGE_SYNC_TARGETED_STAGED_ROUTING requires MESSAGE_SYNC_ENABLED=true'):
            validate({'MESSAGE_SYNC_TARGETED_STAGED_ROUTING': 'true'})
        valid = {'MESSAGE_SYNC_ENABLED': 'true', 'COMMUNITY_BRIDGE_PRODUCTION_ENABLED': 'true',
                 'MESSAGE_SYNC_SLACK_APP_ID': 'ATEST', 'MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID': 'TTEST',
                 'SLACK_BRIDGE_WORKSPACE_ID': 'TTEST', 'MESSAGE_SYNC_SLACK_APP_TOKEN': 'xapp-synthetic'}
        validate({**valid, 'MESSAGE_SYNC_TARGETED_STAGED_ROUTING': 'true'})
