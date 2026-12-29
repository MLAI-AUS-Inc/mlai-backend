"""MLAI Wrapped automatic shows reach the host only when a release sets them."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts.validate_wrapped_deploy_config import (
    ACCESS_TOKEN, AU_WORKSPACE, BASE_URL, KEYS, SECRET_KEYS, SWITCH, VALUE_KEYS, WORKSPACE, validate, validate_single,
)


ROOT = Path(__file__).resolve().parents[1]
# Synthetic values only; the token has the real mi_pat_ shape but no meaning.
TOKEN = "mi_pat_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v"
CONNECTION = {
    BASE_URL: "https://media-intel.example.test",
    WORKSPACE: "00000000-0000-4000-8000-00000000ws01",
    AU_WORKSPACE: "00000000-0000-4000-8000-00000000ws01",
    ACCESS_TOKEN: TOKEN,
}
HOST = ("REDIS_URL=redis://synthetic\n"
        f"{SWITCH}=false\n"
        f"{BASE_URL}=https://host.example.test\n"
        f"{WORKSPACE}=host-workspace\n"
        f"{AU_WORKSPACE}=host-workspace\n"
        f"{ACCESS_TOKEN}=mi_pat_hosthosthosthosthosthosthosthosthosthos\n")


class WrappedDeployValidationTests(unittest.TestCase):
    def test_every_setting_is_optional(self):
        validate({})
        validate({key: "" for key in KEYS})

    def test_switch_on_with_its_connection_passes(self):
        validate({SWITCH: "true", **CONNECTION})
        validate({SWITCH: "false"})
        validate(CONNECTION)

    def test_switch_on_needs_the_connection_in_the_same_release(self):
        for missing in (BASE_URL, WORKSPACE, ACCESS_TOKEN):
            # The pin is dropped with the workspace, so only the switch rule can fail.
            dropped = (WORKSPACE, AU_WORKSPACE) if missing == WORKSPACE else (missing,)
            release = {SWITCH: "true", **{k: v for k, v in CONNECTION.items() if k not in dropped}}
            with self.subTest(missing=missing), self.assertRaises(ValueError) as caught:
                validate(release)
            self.assertIn(missing, str(caught.exception))
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_the_australian_pin_travels_with_and_equals_the_workspace(self):
        for workspace, pin in (("ws-a", ""), ("", "ws-a"), ("ws-a", "ws-b")):
            with self.subTest(workspace=workspace, pin=pin), self.assertRaises(ValueError) as caught:
                validate({WORKSPACE: workspace, AU_WORKSPACE: pin})
            self.assertNotIn("ws-", str(caught.exception))
        validate({WORKSPACE: "ws-a", AU_WORKSPACE: "ws-a"})

    def test_malformed_values_fail_without_echoing_them(self):
        for key, value in ((SWITCH, "1"), (SWITCH, "TRUE"), (SWITCH, "yes"), (SWITCH, "true\nsensitive"),
                           (BASE_URL, "http://sensitive.example.test"),
                           (BASE_URL, "https://sensitive.example.test/"),
                           (BASE_URL, "https://sensitive.example.test/api/mcp"),
                           (BASE_URL, "https://user@sensitive.example.test"),
                           (BASE_URL, "https://Sensitive.example.test"),
                           (WORKSPACE, "sensitive workspace"), (WORKSPACE, "sensitive\n"),
                           (AU_WORKSPACE, "../sensitive"),
                           (ACCESS_TOKEN, "sensitive" * 8), (ACCESS_TOKEN, "mi_pat_sensitive"),
                           (ACCESS_TOKEN, TOKEN + "\nsensitive"), (ACCESS_TOKEN, "Bearer " + TOKEN)):
            with self.subTest(key=key, value=value[:30]), self.assertRaises(ValueError) as caught:
                validate_single(key, value)
            self.assertNotIn("sensitive", str(caught.exception))
            self.assertNotIn("mi_pat_A1", str(caught.exception))
        with self.assertRaises(ValueError):
            validate_single("COMMUNITY_CHAT_WRAPPED_ENABLED", "true")

    def test_every_setting_is_read_by_the_backend(self):
        settings_source = (ROOT / "mlai/settings.py").read_text()
        for key in KEYS:
            # A misspelt name would install a value nothing reads.
            self.assertIn(f"'{key}'", settings_source, key)
        self.assertIn(f"_env_is_true('{SWITCH}', False)", settings_source)


class WrappedDeployWiringTests(unittest.TestCase):
    def test_workflow_carries_variables_and_the_secret_without_defaults(self):
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text()
        for key in VALUE_KEYS:
            self.assertEqual(workflow.count(f"{key}: ${{{{ vars.{key} || '' }}}}"), 1, key)
            self.assertNotIn(f"secrets.{key}", workflow)
        for key in SECRET_KEYS:
            self.assertEqual(workflow.count(f"{key}: ${{{{ secrets.{key} || '' }}}}"), 1, key)
            self.assertNotIn(f"vars.{key}", workflow)

    def test_release_validates_before_touching_the_host(self):
        deploy = (ROOT / "deploy.sh").read_text()
        rsync = deploy.index("rsync -avz")
        self.assertLess(deploy.index("python3 scripts/validate_wrapped_deploy_config.py"), rsync)
        settings_line = next(line for line in deploy.splitlines()
                             if line.startswith("WRAPPED_MEDIA_INTEL_DEPLOY_SETTINGS="))
        self.assertEqual(settings_line.split("=", 1)[1].strip('"').split(), list(VALUE_KEYS))
        install = deploy[rsync:]
        self.assertIn('if [ -n "$MEDIA_INTEL_ACCESS_TOKEN" ]; then\n'
                      '    echo "🔐 Updating media-intel credential (value redacted)..."\n'
                      '    install_remote_env_secret MEDIA_INTEL_ACCESS_TOKEN "$MEDIA_INTEL_ACCESS_TOKEN"', install)

    def test_host_scripts_accept_only_their_own_keys(self):
        values = (ROOT / "scripts/upsert_env_value_from_stdin.sh").read_text()
        secrets = (ROOT / "scripts/upsert_env_secret_from_stdin.sh").read_text()
        for key in VALUE_KEYS:
            self.assertEqual(values.count(key), 2, key)
            self.assertNotIn(key, secrets)
        self.assertIn(f"  {ACCESS_TOKEN}|\\\n", secrets)
        self.assertNotIn(ACCESS_TOKEN, values)


class WrappedReleaseTests(unittest.TestCase):
    """Run deploy.sh's own Wrapped blocks against a sandbox host .env."""

    def release(self, host, variables):
        deploy = (ROOT / "deploy.sh").read_text()
        rsync = deploy.index("rsync -avz")
        early_start = deploy.index("WRAPPED_MEDIA_INTEL_DEPLOY_SETTINGS=")
        early = deploy[early_start:deploy.index("python3 scripts/validate_wrapped_deploy_config.py\n", early_start)
                       + len("python3 scripts/validate_wrapped_deploy_config.py\n")]
        secret_start = deploy.index('if [ -n "$MEDIA_INTEL_ACCESS_TOKEN" ]; then', rsync)
        secret = deploy[secret_start:deploy.index("fi\n", secret_start) + len("fi\n")]
        loop_start = deploy.index("for wrapped_setting in $WRAPPED_MEDIA_INTEL_DEPLOY_SETTINGS; do", rsync)
        loop = deploy[loop_start:deploy.index("done\n", loop_start) + len("done\n")]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for name in ("upsert_env_value_from_stdin.sh", "upsert_env_secret_from_stdin.sh",
                         "validate_wrapped_deploy_config.py"):
                shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
            env_file = root / ".env"
            env_file.write_text(host)
            script = "\n".join([
                "set -euo pipefail",
                early,
                'install_remote_env_secret() { printf "%s" "$2" | bash scripts/upsert_env_secret_from_stdin.sh "$1"; }',
                'install_remote_env_value() { printf "%s" "$2" | bash scripts/upsert_env_value_from_stdin.sh "$1"; }',
                secret,
                loop,
            ])
            result = subprocess.run(["bash", "-c", script], cwd=root, env={"PATH": os.defpath, **variables},
                                    capture_output=True, text=True, check=False)
            return result, env_file.read_text()

    def test_unset_or_empty_variables_leave_the_host_untouched(self):
        for host in (HOST, "REDIS_URL=redis://synthetic\n"):
            for variables in ({}, {key: "" for key in KEYS}):
                with self.subTest(host=len(host), variables=bool(variables)):
                    result, text = self.release(host, variables)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(text, host, "an unset variable must never write or clear a value")

    def test_switching_on_installs_the_switch_and_its_connection_once(self):
        result, text = self.release(HOST, {SWITCH: "true", **CONNECTION})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        self.assertIn("REDIS_URL=redis://synthetic\n", text)
        for key, value in {SWITCH: "true", **CONNECTION}.items():
            self.assertEqual(text.count(f"{key}="), 1, key)
            self.assertIn(f"{key}={value}\n", text)
        result, text = self.release(text, {SWITCH: "false"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{SWITCH}=false\n", text)
        self.assertIn(f"{ACCESS_TOKEN}={TOKEN}\n", text, "turning shows off keeps the connection")

    def test_a_bad_release_is_refused_before_any_host_write(self):
        for variables in ({SWITCH: "yes"},
                          {SWITCH: "true"},
                          {SWITCH: "true", **CONNECTION, AU_WORKSPACE: "another-workspace"},
                          {**CONNECTION, ACCESS_TOKEN: "not-a-media-intel-token-but-long-enough"},
                          {BASE_URL: "https://media-intel.example.test/api/mcp"}):
            with self.subTest(variables=sorted(variables)):
                result, text = self.release(HOST, variables)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(text, HOST)
                self.assertNotIn(TOKEN, result.stdout + result.stderr)

    def test_host_scripts_refuse_malformed_payloads_directly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for name in ("upsert_env_value_from_stdin.sh", "upsert_env_secret_from_stdin.sh",
                         "validate_wrapped_deploy_config.py"):
                shutil.copy2(ROOT / "scripts" / name, root / "scripts" / name)
            (root / ".env").write_text(HOST)

            def upsert(script, key, value):
                return subprocess.run(["bash", str(root / "scripts" / script), key], input=value, text=True,
                                      capture_output=True, env={"PATH": os.defpath}, check=False)

            for key, value in ((SWITCH, ""), (SWITCH, "on"), (BASE_URL, "https://x.example.test\nINJECTED=1"),
                               (WORKSPACE, "ws a")):
                self.assertNotEqual(upsert("upsert_env_value_from_stdin.sh", key, value).returncode, 0, key)
            for value in ("", "mi_pat_short", TOKEN + "\nINJECTED=1", "x" * 64):
                result = upsert("upsert_env_secret_from_stdin.sh", ACCESS_TOKEN, value)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("INJECTED", result.stdout + result.stderr)
            self.assertNotEqual(upsert("upsert_env_value_from_stdin.sh", ACCESS_TOKEN, TOKEN).returncode, 0)
            self.assertNotEqual(upsert("upsert_env_secret_from_stdin.sh", BASE_URL, "x" * 40).returncode, 0)
            self.assertEqual((root / ".env").read_text(), HOST)
            self.assertEqual(upsert("upsert_env_secret_from_stdin.sh", ACCESS_TOKEN, TOKEN).returncode, 0)
            self.assertIn(f"{ACCESS_TOKEN}={TOKEN}\n", (root / ".env").read_text())


if __name__ == "__main__":
    unittest.main()
