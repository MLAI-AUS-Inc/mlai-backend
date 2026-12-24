"""CRM release switches reach the host only when a release sets them."""

import os
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts.validate_crm_deploy_config import FLAG_KEYS, KEYS, validate, validate_single


ROOT = Path(__file__).resolve().parents[1]
SID = "MG" + "0123456789abcdef" * 2


class CrmDeployConfigTests(unittest.TestCase):
    def test_every_setting_is_optional(self):
        validate({})
        validate({key: "" for key in KEYS})

    def test_valid_settings_pass(self):
        validate({**{key: "true" for key in FLAG_KEYS},
                  "LISTMONK_BASE_URL": "http://listmonk:9000",
                  "LISTMONK_API_USER": "mlai-backend",
                  "TWILIO_MESSAGING_SERVICE_SID": SID})
        validate({key: "false" for key in FLAG_KEYS})

    def test_malformed_settings_fail_without_echoing_them(self):
        for key, value in (("COMMUNITY_CHAT_CRM_ENABLED", "yes-sensitive"),
                           ("CRM_SMS_ENABLED", "TRUE"),
                           ("LISTMONK_BASE_URL", "http://user:sensitive@listmonk:9000"),
                           ("LISTMONK_BASE_URL", "http://listmonk:9000/api?token=sensitive"),
                           ("LISTMONK_BASE_URL", "ftp://listmonk"),
                           ("LISTMONK_API_USER", "sensitive user"),
                           ("TWILIO_MESSAGING_SERVICE_SID", "AC" + SID[2:]),
                           ("CRM_SENDING_ENABLED", "true\nsensitive")):
            with self.subTest(key=key), self.assertRaises(ValueError) as caught:
                validate({key: value})
            self.assertNotIn("sensitive", str(caught.exception))
        with self.assertRaises(ValueError):
            validate_single("LISTMONK_API_TOKEN", "x" * 40)

    def test_daily_refresh_hour_is_a_strict_local_hour(self):
        for hour in ("0", "6", "23"):
            validate_single("CRM_ENGAGEMENT_REFRESH_HOUR", hour)
        for hour in ("24", "-1", "1.5", "06", "secret"):
            with self.subTest(hour=hour), self.assertRaises(ValueError):
                validate_single("CRM_ENGAGEMENT_REFRESH_HOUR", hour)

    def test_preflight_configuration_accepts_secret_references_and_rejects_values(self):
        seed = {'provider': 'gmail', 'address': 'seed@example.test', 'imap_host': 'imap.gmail.com',
            'auth': 'xoauth2', 'secret_env': 'CRM_SEED_GMAIL_TOKEN', 'enabled': False}
        validate_single('CRM_SEED_MAILBOXES', json.dumps([seed]))
        validate_single('RSPAMD_URL', 'http://rspamd:11333')
        for key, value in (('RSPAMD_URL', 'http://user:sensitive@rspamd:11333'),
                ('CRM_SEED_MAILBOXES', json.dumps([{**seed, 'password': 'sensitive'}])),
                ('CRM_SEED_MAILBOXES', json.dumps([{**seed, 'secret_env': 'RESEND_API_KEY'}]))):
            with self.subTest(key=key), self.assertRaises(ValueError) as caught:
                validate_single(key, value)
            self.assertNotIn('sensitive', str(caught.exception))

    def test_host_upsert_accepts_crm_settings_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for name in ("upsert_env_value_from_stdin.sh", "validate_crm_deploy_config.py"):
                shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
            (root / "crm" / "deliverability").mkdir(parents=True)
            (root / "crm" / "__init__.py").touch()
            (root / "crm" / "deliverability" / "__init__.py").touch()
            shutil.copy2(ROOT / "crm" / "deliverability" / "policy.py", root / "crm" / "deliverability" / "policy.py")
            env_file = root / ".env"
            env_file.write_text("REDIS_URL=redis://synthetic\nCRM_SMS_ENABLED=false\n")

            def upsert(key, value):
                return subprocess.run(["bash", str(root / "scripts/upsert_env_value_from_stdin.sh"), key],
                    input=value, text=True, capture_output=True, env={"PATH": os.defpath}, check=False)

            for key in FLAG_KEYS:
                self.assertEqual(upsert(key, "true").returncode, 0, key)
            self.assertEqual(upsert("LISTMONK_BASE_URL", "http://listmonk:9000").returncode, 0)
            self.assertEqual(upsert("TWILIO_MESSAGING_SERVICE_SID", SID).returncode, 0)
            before = env_file.read_bytes()
            result = upsert("CRM_SENDING_ENABLED", "sensitive")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("sensitive", result.stdout + result.stderr)
            self.assertEqual(env_file.read_bytes(), before)
            text = env_file.read_text()
            self.assertIn("REDIS_URL=redis://synthetic\n", text)
            self.assertIn("CRM_SMS_ENABLED=true\n", text)
            self.assertEqual(text.count("CRM_SMS_ENABLED="), 1)
            self.assertIn("LISTMONK_BASE_URL=http://listmonk:9000\n", text)

    def test_listmonk_token_is_an_allowed_secret(self):
        secret_script = (ROOT / "scripts/upsert_env_secret_from_stdin.sh").read_text()
        self.assertIn("LISTMONK_API_TOKEN) ;;", secret_script)

    def test_resend_read_key_must_be_a_bare_key(self):
        import subprocess
        script = ROOT / "scripts/upsert_env_secret_from_stdin.sh"
        for bad in ("Bearer re_abcdefghijklmnopqrstuvwxyz0123456789",
                    '"re_abcdefghijklmnopqrstuvwxyz0123456789"',
                    "re_abcdefghijklmnopqrstuvwxyz\n0123456789"):
            with self.subTest(bad=bad[:6]):
                result = subprocess.run(["bash", str(script), "RESEND_READ_API_KEY"], input=bad,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("abcdefghij", result.stderr)
        deploy = (ROOT / "deploy.sh").read_text()
        self.assertIn('[ "$crm_delivery_secret" = "RESEND_READ_API_KEY" ] && ! [[ "${!crm_delivery_secret}" =~ ^re_[A-Za-z0-9_]+$ ]]', deploy)

    def test_test_inbox_passwords_reach_the_host_and_must_be_app_passwords(self):
        import shutil
        import subprocess
        import tempfile
        names = ("CRM_SEED_GMAIL_PASSWORD", "CRM_SEED_YAHOO_PASSWORD", "CRM_SEED_ICLOUD_PASSWORD")
        deploy = (ROOT / "deploy.sh").read_text()
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertIn("for crm_seed_secret in " + " ".join(names) + "; do", deploy)
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "scripts/upsert_env_secret_from_stdin.sh"
            script.parent.mkdir()
            shutil.copy(ROOT / "scripts/upsert_env_secret_from_stdin.sh", script)
            def upsert(key, value):
                return subprocess.run(["bash", str(script), key], input=value, capture_output=True, text=True)
            for name in names:
                self.assertIn(f"{name}: ${{{{ secrets.{name} || '' }}}}", workflow)
                self.assertEqual(upsert(name, "abcd-efgh-ijkl-mnop").returncode, 0, name)
                for bad in ("short", "abcd efgh ijkl mnop", "abcdefghijklmnop\nEXTRA=1"):
                    result = upsert(name, bad)
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn(bad, result.stdout + result.stderr)
            self.assertEqual((Path(folder) / ".env").read_text(), "".join(f"{name}=abcd-efgh-ijkl-mnop\n" for name in names))
            self.assertEqual(upsert("CRM_SEED_OTHER_PASSWORD", "abcd-efgh-ijkl-mnop").returncode, 64)

    def test_release_validates_early_and_installs_only_set_values(self):
        deploy = (ROOT / "deploy.sh").read_text()
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertLess(deploy.index("python3 scripts/validate_crm_deploy_config.py"),
                        deploy.index("rsync -avz"))
        settings_line = next(line for line in deploy.splitlines() if line.startswith("CRM_DEPLOY_SETTINGS="))
        self.assertEqual(settings_line.split("=", 1)[1].strip('"').split(), list(KEYS))
        for key in KEYS:
            self.assertIn(f"{key}: ${{{{ vars.{key} || '' }}}}", workflow)
        self.assertIn("LISTMONK_API_TOKEN: ${{ secrets.LISTMONK_API_TOKEN || '' }}", workflow)
        install = deploy[deploy.index("rsync -avz"):]
        self.assertIn('    if [ -n "${!crm_setting}" ]; then\n'
                      '        install_remote_env_value "$crm_setting" "${!crm_setting}"', install)
        self.assertIn('if [ -n "$LISTMONK_API_TOKEN" ]; then\n'
                      '    install_remote_env_secret LISTMONK_API_TOKEN "$LISTMONK_API_TOKEN"', install)


if __name__ == "__main__":
    unittest.main()
