"""Valley release configuration must not break existing host trust boundaries."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts.validate_valley_mcp_deploy_config import validate


ROOT = Path(__file__).resolve().parents[1]


class ValleyMcpDeployConfigTests(unittest.TestCase):
    def test_unset_optional_values_preserve_existing_rollout(self):
        validate({})
        validate({"VALLEY_MCP_ENABLED": "true"})
        validate({"VALLEY_MCP_ENABLED": "true", "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED": "true",
                  "VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN": "synthetic-public-proof-123456"})

    def test_unified_settings_validate_without_disclosing_secret(self):
        validate({"MLAI_MCP_ENABLED": "true", "MLAI_MCP_COMMUNITY_ENABLED": "true",
                  "MLAI_MCP_COMMUNITY_RELAY_URL": "https://chat.mlai.au",
                  "MLAI_MCP_COMMUNITY_SECRET": "synthetic-secret-at-least-32-bytes",
                  "MLAI_MCP_CLIENT_INSTALL_URLS": '{"cursor":"https://cursor.com/marketplace/mlai"}'})
        for key, value in (("MLAI_MCP_COMMUNITY_SECRET", "sensitive-too-short"),
                           ("MLAI_MCP_COMMUNITY_RELAY_URL", "https://name:sensitive@example.test"),
                           ("MLAI_MCP_CLIENT_INSTALL_URLS", '{"cursor":"javascript:sensitive"}')):
            with self.subTest(key=key), self.assertRaises(ValueError) as error:
                validate({key: value})
            self.assertNotIn("sensitive", str(error.exception))
        with self.assertRaises(ValueError):
            validate({"MLAI_MCP_COMMUNITY_ENABLED": "true"})
        validate({"VALLEY_MCP_ENABLED": "true", "MLAI_MCP_ENABLED": "true"})

    def test_only_one_lowercase_review_digest_or_empty_is_accepted(self):
        key = "MLAI_MCP_REVIEW_PROFILE_SHA256"
        digest = "0123456789abcdef" * 4
        validate({key: ""})
        validate({key: digest})
        for invalid in (digest.upper(), digest[:-1], digest + "0", "g" * 64, digest + " ",
                        digest + "\n", digest + "," + digest, "raw-profile-id", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError) as error:
                validate({key: invalid})
            self.assertNotIn(str(invalid), str(error.exception))

    def test_invalid_input_is_rejected_without_echoing_its_value(self):
        for key, value in (("VALLEY_MCP_ENABLED", "yes"),
                           ("COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED", "typo"),
                           ("VALLEY_MCP_PUBLIC_BASE_URL", "https://user:sensitive@example.com"),
                           ("VALLEY_MCP_PUBLIC_BASE_URL", "http://api.mlai.au"),
                           ("VALLEY_MCP_PUBLIC_BASE_URL", "https://api.mlai.au/mcp/valley"),
                           ("VALLEY_MCP_PUBLIC_BASE_URL", "https://api.mlai.au?secret=sensitive"),
                           ("VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN", "proof-one\nproof-two")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError) as error:
                validate({key: value})
            self.assertNotIn(value, str(error.exception))
        with self.assertRaisesRegex(ValueError, "requires the startup update gate"):
            validate({"VALLEY_MCP_ENABLED": "true", "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED": "false"})

    def test_host_upsert_preserves_unrelated_settings_and_refuses_proof_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for name in ("upsert_env_value_from_stdin.sh", "validate_valley_mcp_deploy_config.py"):
                shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
            env_file = root / ".env"
            env_file.write_text("REDIS_URL=redis://synthetic\nCOMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=true\n")

            def upsert(key, value):
                return subprocess.run(["bash", str(root / "scripts/upsert_env_value_from_stdin.sh"), key],
                    input=value, text=True, capture_output=True, env={"PATH": os.defpath}, check=False)

            self.assertEqual(upsert("VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN", "synthetic-public-proof-one").returncode, 0)
            self.assertEqual(upsert("VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN", "synthetic-public-proof-one").returncode, 0)
            before = env_file.read_bytes()
            result = upsert("VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN", "synthetic-public-proof-two")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(env_file.read_bytes(), before)
            self.assertNotIn("synthetic-public-proof", result.stdout + result.stderr)
            self.assertNotEqual(upsert("VALLEY_MCP_PUBLIC_BASE_URL", "https://bad.example/?token=sensitive").returncode, 0)
            self.assertEqual(env_file.read_bytes(), before)
            self.assertEqual(upsert("VALLEY_MCP_ENABLED", "true").returncode, 0)
            key = "MLAI_MCP_REVIEW_PROFILE_SHA256"
            digest = "a1" * 32
            self.assertEqual(upsert(key, digest).returncode, 0)
            self.assertIn(f"{key}={digest}\n", env_file.read_text())
            before = env_file.read_bytes()
            for invalid in (digest.upper(), digest + "\n", digest + "\x00"):
                result = upsert(key, invalid)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(digest, (result.stdout + result.stderr).lower())
                self.assertEqual(env_file.read_bytes(), before)
            self.assertEqual(upsert(key, "").returncode, 0)
            self.assertIn(f"{key}=\n", env_file.read_text())
            self.assertNotIn(digest, env_file.read_text())
            self.assertIn("REDIS_URL=redis://synthetic\n", env_file.read_text())
            self.assertIn("COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=true\n", env_file.read_text())

    def test_workflow_validates_and_transmits_public_values_before_runtime_replace(self):
        deploy = (ROOT / "deploy.sh").read_text()
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
        self.assertLess(deploy.index("python3 scripts/validate_valley_mcp_deploy_config.py"),
                        deploy.index("rsync -avz"))
        for key in ("VALLEY_MCP_ENABLED", "VALLEY_MCP_PUBLIC_BASE_URL", "MLAI_MCP_REVIEW_PROFILE_SHA256",
                    "VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN", "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED"):
            self.assertIn(f"{key}: ${{{{ vars.{key}", workflow)
            self.assertIn(f'install_remote_env_value {key} "${key}"', deploy)
        self.assertIn('if [ -n "$COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED" ]; then', deploy)
        self.assertIn('if [ -n "$VALLEY_MCP_DOMAIN_VERIFICATION_TOKEN" ]; then', deploy)


if __name__ == "__main__":
    unittest.main()
