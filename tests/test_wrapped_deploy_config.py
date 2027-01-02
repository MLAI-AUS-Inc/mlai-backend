"""MLAI Wrapped switches, connection and pins reach the host only when a release sets them."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

from scripts.validate_wrapped_deploy_config import (
    ACCESS_TOKEN, AU_BUCKET, AU_ORIGINS, AU_WORKSPACE, AUDIENCE, BACKEND_URL, BASE_URL, HOST_DEDICATED_BASE_URL,
    HOST_DEDICATED_TOKEN_SET, HOST_DEDICATED_WORKSPACE, KEYS, LIVE_CAPTURE, MASTER, PHOTO_UPLOAD, SECRET_KEYS, SWITCH,
    VALUE_KEYS, WORKSPACE, validate as validate_deploy, validate_single,
)


ROOT = Path(__file__).resolve().parents[1]
# Production's API origin, which the host serves as DEFAULT_BACKEND_URL.
BACKEND = "https://api.mlai.au"
# Synthetic values only; the token has the real mi_pat_ shape but no meaning.
TOKEN = "mi_pat_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v"
CONNECTION = {
    BASE_URL: "https://media-intel.example.test",
    WORKSPACE: "00000000-0000-4000-8000-00000000ws01",
    AU_WORKSPACE: "00000000-0000-4000-8000-00000000ws01",
    AU_ORIGINS: f"{BACKEND},https://media-intel.example.test,https://files.media-intel.example.test",
    AU_BUCKET: "wrapped-au.example.test",
    ACCESS_TOKEN: TOKEN,
}
# The settings community_chat.media_intel_shows.call needed before this deploy
# carried the Australian origins.
WITHOUT_AU_PINS = {k: v for k, v in CONNECTION.items() if k != AU_ORIGINS}
HOST = ("REDIS_URL=redis://synthetic\n"
        f"{SWITCH}=false\n"
        f"{BASE_URL}=https://host.example.test\n"
        f"{WORKSPACE}=host-workspace\n"
        f"{AU_WORKSPACE}=host-workspace\n"
        f"{AU_ORIGINS}={BACKEND},https://host.example.test\n"
        f"{AU_BUCKET}=host-bucket\n"
        f"{ACCESS_TOKEN}=mi_pat_hosthosthosthosthosthosthosthosthosthos\n")


# A host whose Wrapped shows use a complete dedicated connection (workspace A)
# while the admin stat sheet exporter uses a distinct shared one (workspace B).
DEDICATED_BASE = "https://wrapped-a.example.test"
DEDICATED_WORKSPACE = "workspace-a"
DEDICATED_TOKEN = "mi_pat_" + "dedicatedDEDICATEDdedicatedDEDICATEDded"
DEDICATED_PINS = {AU_WORKSPACE: DEDICATED_WORKSPACE, AU_ORIGINS: f"{BACKEND},{DEDICATED_BASE}"}
DEDICATED_HOST = ("REDIS_URL=redis://synthetic\n"
                  f"COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_BASE_URL={DEDICATED_BASE}\n"
                  f"COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_WORKSPACE_ID={DEDICATED_WORKSPACE}\n"
                  f"COMMUNITY_CHAT_WRAPPED_MEDIA_INTEL_ACCESS_TOKEN={DEDICATED_TOKEN}\n"
                  f"{BASE_URL}=https://exporter-b.example.test\n"
                  f"{WORKSPACE}=workspace-b\n"
                  f"{ACCESS_TOKEN}=mi_pat_exporterEXPORTERexporterEXPORTERexp\n"
                  + "".join(f"{key}={value}\n" for key, value in DEDICATED_PINS.items()))
DEDICATED = {HOST_DEDICATED_BASE_URL: DEDICATED_BASE, HOST_DEDICATED_WORKSPACE: DEDICATED_WORKSPACE,
             HOST_DEDICATED_TOKEN_SET: "1"}


def validate(release, host=None):
    validate_deploy({BACKEND_URL: BACKEND, **(host or {}), **release})


class WrappedDeployValidationTests(unittest.TestCase):
    def test_every_setting_is_optional(self):
        validate({})
        validate({key: "" for key in KEYS})

    def test_switch_on_with_its_connection_passes(self):
        validate({SWITCH: "true", **CONNECTION})
        validate({SWITCH: "false"})
        validate(CONNECTION)

    def test_switch_on_needs_the_connection_and_pins_in_the_same_release(self):
        # Each pin is dropped with the value it must match, so only the switch rule can fail.
        paired = {WORKSPACE: (WORKSPACE, AU_WORKSPACE), BASE_URL: (BASE_URL, AU_ORIGINS)}
        for missing in (BASE_URL, WORKSPACE, ACCESS_TOKEN):
            dropped = paired.get(missing, (missing,))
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

    def test_switch_on_without_the_australian_origins_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            validate({SWITCH: "true", **WITHOUT_AU_PINS})
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_switch_on_needs_no_bucket(self):
        # Finished videos stay in media-intel; the bucket is carried only for copies an earlier release made.
        validate({SWITCH: "true", **{k: v for k, v in CONNECTION.items() if k != AU_BUCKET}})
        validate({SWITCH: "true", **CONNECTION, AU_BUCKET: ""})

    def test_the_matcher_origin_travels_with_and_equals_the_connection_origin(self):
        base, origins = CONNECTION[BASE_URL], CONNECTION[AU_ORIGINS]
        for release in ({BASE_URL: base},
                        {AU_ORIGINS: origins},
                        {BASE_URL: "https://moved.example.test", AU_ORIGINS: origins},
                        {BASE_URL: base, AU_ORIGINS: f"{base},{BACKEND}"}):
            with self.subTest(release=release), self.assertRaises(ValueError) as caught:
                validate(release)
            self.assertNotIn("example.test", str(caught.exception))
        validate({BASE_URL: base, AU_ORIGINS: origins})

    def test_the_first_australian_origin_must_be_the_deployed_backend(self):
        base = CONNECTION[BASE_URL]
        for backend, origins in ((BACKEND, f"https://mlai.au,{base}"), ("", f"{BACKEND},{base}"),
                                 ("https://staging.example.test", f"{BACKEND},{base}")):
            with self.subTest(backend=backend, origins=origins), self.assertRaises(ValueError) as caught:
                validate_deploy({BACKEND_URL: backend, BASE_URL: base, AU_ORIGINS: origins})
            self.assertNotIn("mlai.au", str(caught.exception))
            self.assertNotIn("example.test", str(caught.exception))
        validate({BASE_URL: base, AU_ORIGINS: f"{BACKEND},{base}"})

    def test_malformed_values_fail_without_echoing_them(self):
        for key, value in ((SWITCH, "1"), (SWITCH, "TRUE"), (SWITCH, "yes"), (SWITCH, "true\nsensitive"),
                           (BASE_URL, "http://sensitive.example.test"),
                           (BASE_URL, "https://sensitive.example.test/"),
                           (BASE_URL, "https://sensitive.example.test/api/mcp"),
                           (BASE_URL, "https://user@sensitive.example.test"),
                           (BASE_URL, "https://Sensitive.example.test"),
                           (WORKSPACE, "sensitive workspace"), (WORKSPACE, "sensitive\n"),
                           (AU_WORKSPACE, "../sensitive"),
                           (AU_ORIGINS, "https://sensitive.example.test"),
                           (AU_ORIGINS, ",".join(["https://sensitive.example.test"] * 4)),
                           (AU_ORIGINS, "https://a.sensitive.test, https://b.sensitive.test"),
                           (AU_ORIGINS, "https://a.sensitive.test,https://b.sensitive.test/"),
                           (AU_ORIGINS, "https://a.sensitive.test,http://b.sensitive.test"),
                           (AU_ORIGINS, "https://a.sensitive.test,https://B.sensitive.test"),
                           (AU_ORIGINS, "https://a.sensitive.test,https://b.sensitive.test\n"),
                           (AU_BUCKET, "Sensitive-bucket"), (AU_BUCKET, "sensitive_bucket"),
                           (AU_BUCKET, "sensitive/bucket"), (AU_BUCKET, "sensitive-"), (AU_BUCKET, "s" * 64),
                           (ACCESS_TOKEN, "sensitive" * 8), (ACCESS_TOKEN, "mi_pat_sensitive"),
                           (ACCESS_TOKEN, TOKEN + "\nsensitive"), (ACCESS_TOKEN, "Bearer " + TOKEN)):
            with self.subTest(key=key, value=value[:30]), self.assertRaises(ValueError) as caught:
                validate_single(key, value)
            self.assertNotIn("sensitive", str(caught.exception))
            self.assertNotIn("mi_pat_A1", str(caught.exception))
        for key in (MASTER, LIVE_CAPTURE, PHOTO_UPLOAD):
            for value in ("1", "on", "True", "true\nsensitive"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError) as caught:
                    validate_single(key, value)
                self.assertNotIn("sensitive", str(caught.exception))
        # Draining the worker after a switch-off stays a host decision.
        with self.assertRaises(ValueError):
            validate_single("COMMUNITY_CHAT_WRAPPED_WORKER_ENABLED", "true")

    def test_the_switches_are_set_independently(self):
        # Turning shows on implies neither the master switch nor live capture nor the photo upload.
        for release in ({MASTER: "true"}, {LIVE_CAPTURE: "true"}, {MASTER: "false", LIVE_CAPTURE: "true"},
                        {PHOTO_UPLOAD: "true"}, {LIVE_CAPTURE: "false", PHOTO_UPLOAD: "true"},
                        {MASTER: "true", LIVE_CAPTURE: "false", SWITCH: "true", **CONNECTION}):
            with self.subTest(release=sorted(release)):
                validate(release)

    def test_the_audience_is_one_the_backend_accepts(self):
        for value in ("allowlist", "pilot", "members"):
            validate({AUDIENCE: value})
        for value in ("everyone", "Members", "members ", "pilot\nsensitive", "true"):
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                validate_single(AUDIENCE, value)
            self.assertNotIn("sensitive", str(caught.exception))


class DedicatedConnectionValidationTests(unittest.TestCase):
    """With a dedicated connection on the host, the pins must describe it."""

    def test_pins_for_the_shared_connection_conflict_with_the_dedicated_one(self):
        for release in ({SWITCH: "true", **CONNECTION},
                        {AU_ORIGINS: CONNECTION[AU_ORIGINS]},
                        {AU_WORKSPACE: CONNECTION[AU_WORKSPACE]},
                        {**DEDICATED_PINS, AU_WORKSPACE: "workspace-b"}):
            with self.subTest(release=sorted(release)), self.assertRaises(ValueError) as caught:
                validate(release, DEDICATED)
            message = str(caught.exception)
            self.assertIn("dedicated", message)
            for value in ("example.test", "workspace-", TOKEN):
                self.assertNotIn(value, message)

    def test_pins_for_the_dedicated_connection_pass_and_the_exporter_may_move(self):
        validate({SWITCH: "true", **DEDICATED_PINS}, DEDICATED)
        validate({SWITCH: "true", **DEDICATED_PINS, BASE_URL: "https://exporter-c.example.test",
                  WORKSPACE: "workspace-c", ACCESS_TOKEN: TOKEN}, DEDICATED)
        # The shared connection alone no longer needs pins: it serves only the exporter.
        validate({BASE_URL: "https://exporter-c.example.test", WORKSPACE: "workspace-c"}, DEDICATED)
        # The host value is read as the backend reads it.
        validate(DEDICATED_PINS, {**DEDICATED, HOST_DEDICATED_BASE_URL: f' "{DEDICATED_BASE}/" '})

    def test_switch_on_needs_every_dedicated_pin_in_the_same_release(self):
        validate({SWITCH: "true", **DEDICATED_PINS, AU_BUCKET: ""}, DEDICATED)
        for missing in DEDICATED_PINS:
            release = {SWITCH: "true", **{k: v for k, v in DEDICATED_PINS.items() if k != missing}}
            with self.subTest(missing=missing), self.assertRaises(ValueError) as caught:
                validate(release, DEDICATED)
            self.assertIn(missing, str(caught.exception))

    def test_an_incomplete_dedicated_connection_refuses_pins_and_switch_on(self):
        for host in ({HOST_DEDICATED_BASE_URL: DEDICATED_BASE},
                     {**DEDICATED, HOST_DEDICATED_TOKEN_SET: "0"},
                     {HOST_DEDICATED_TOKEN_SET: "1"}):
            for release in ({SWITCH: "true", **DEDICATED_PINS}, DEDICATED_PINS):
                with self.subTest(host=sorted(host), release=sorted(release)), \
                        self.assertRaises(ValueError) as caught:
                    validate(release, host)
                self.assertIn("incomplete", str(caught.exception))
            # Unrelated settings still deploy.
            validate({MASTER: "true", BASE_URL: "https://exporter-c.example.test", WORKSPACE: "workspace-c"}, host)


class WrappedDeployWiringTests(unittest.TestCase):
    def test_the_deploy_step_carries_variables_and_the_secret_without_defaults(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
        steps = [(job, step) for job, spec in workflow["jobs"].items() for step in spec.get("steps", [])]
        deploy_env = next(step["env"] for job, step in steps if job == "deploy" and step.get("name") == "Deploy")
        for key in VALUE_KEYS:
            self.assertEqual(deploy_env.get(key), f"${{{{ vars.{key} || '' }}}}", key)
        for key in SECRET_KEYS:
            self.assertEqual(deploy_env.get(key), f"${{{{ secrets.{key} || '' }}}}", key)
        # No other step receives the credential.
        carriers = [(job, step.get("name")) for job, step in steps if ACCESS_TOKEN in (step.get("env") or {})]
        self.assertEqual(carriers, [("deploy", "Deploy")])


class WrappedReleaseTests(unittest.TestCase):
    """Run deploy.sh's own Wrapped blocks against a sandbox host .env."""

    def release(self, host, variables):
        deploy = (ROOT / "deploy.sh").read_text()
        rsync = deploy.index("rsync -avz")
        early_start = deploy.index("WRAPPED_MEDIA_INTEL_DEPLOY_SETTINGS=")
        early_end = "python3 scripts/validate_wrapped_deploy_config.py --values-only\n"
        early = deploy[early_start:deploy.index(early_end, early_start) + len(early_end)]
        # The read-only host probe and the full check.
        probe_start = deploy.index("wrapped_host_connection=$(ssh", early_start)
        probe_end = "python3 scripts/validate_wrapped_deploy_config.py\n"
        probe = deploy[probe_start:deploy.index(probe_end, probe_start) + len(probe_end)]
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
                # The host is this sandbox; ssh runs its remote command locally.
                f"PROJECT_DIR={root}",
                "DEPLOY_SSH_TARGET=sandbox",
                'ssh() { shift; eval "$1"; }',
                probe,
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
                          {BASE_URL: "https://media-intel.example.test/api/mcp"},
                          {SWITCH: "true", **WITHOUT_AU_PINS},
                          {BASE_URL: "https://moved.example.test"},
                          {BASE_URL: "https://moved.example.test", WORKSPACE: "moved", AU_WORKSPACE: "moved"},
                          {AU_ORIGINS: f"{BACKEND},https://moved.example.test"},
                          {SWITCH: "true", **CONNECTION,
                           AU_ORIGINS: f"https://mlai.au,{CONNECTION[BASE_URL]}"}):
            with self.subTest(variables=sorted(variables)):
                result, text = self.release(HOST, variables)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(text, HOST)
                self.assertNotIn(TOKEN, result.stdout + result.stderr)

    def test_moving_the_connection_origin_installs_its_matcher_pin_with_it(self):
        moved = {BASE_URL: "https://moved.example.test",
                 AU_ORIGINS: f"{BACKEND},https://moved.example.test"}
        result, text = self.release(HOST, moved)
        self.assertEqual(result.returncode, 0, result.stderr)
        for key, value in moved.items():
            self.assertEqual(text.count(f"{key}="), 1, key)
            self.assertIn(f"{key}={value}\n", text)
        self.assertIn(f"{AU_BUCKET}=host-bucket\n", text)

    def test_the_master_and_live_capture_switches_install_only_when_set(self):
        result, text = self.release(HOST, {MASTER: "true", LIVE_CAPTURE: "true"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{MASTER}=true\n", text)
        self.assertIn(f"{LIVE_CAPTURE}=true\n", text)
        self.assertIn(f"{SWITCH}=false\n", text, "live capture never turns shows on")
        result, text = self.release(text, {LIVE_CAPTURE: "false"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((text.count(f"{LIVE_CAPTURE}="), text.count(f"{MASTER}=")), (1, 1))
        self.assertIn(f"{LIVE_CAPTURE}=false\n", text)
        self.assertIn(f"{MASTER}=true\n", text, "an unset master switch keeps the host value")
        for variables in ({MASTER: "on"}, {LIVE_CAPTURE: "1"}):
            result, unchanged = self.release(text, variables)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(unchanged, text)

    def test_the_photo_upload_switch_and_audience_install_only_when_set(self):
        result, text = self.release(HOST, {PHOTO_UPLOAD: "true", AUDIENCE: "members"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{PHOTO_UPLOAD}=true\n", text)
        self.assertIn(f"{AUDIENCE}=members\n", text)
        self.assertNotIn(f"{LIVE_CAPTURE}=", text, "the upload never turns the camera check on")
        self.assertIn(f"{SWITCH}=false\n", text, "the upload never turns shows on")
        result, text = self.release(text, {PHOTO_UPLOAD: "false"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((text.count(f"{PHOTO_UPLOAD}="), text.count(f"{AUDIENCE}=")), (1, 1))
        self.assertIn(f"{PHOTO_UPLOAD}=false\n", text)
        self.assertIn(f"{AUDIENCE}=members\n", text, "an unset audience keeps the host value")
        for variables in ({PHOTO_UPLOAD: "1"}, {AUDIENCE: "everyone"}):
            result, unchanged = self.release(text, variables)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(unchanged, text)

    def test_shared_pins_never_overwrite_a_working_dedicated_connection(self):
        # The documented switch-on release for the shared exporter connection.
        shared = {SWITCH: "true", **CONNECTION}
        result, text = self.release(DEDICATED_HOST, shared)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dedicated", result.stderr)
        self.assertEqual(text, DEDICATED_HOST, "nothing is written, so shows and withdrawals keep working")
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        self.assertNotIn(DEDICATED_TOKEN, result.stdout + result.stderr)

    def test_dedicated_pins_install_and_leave_the_dedicated_connection_alone(self):
        release = {SWITCH: "true", **DEDICATED_PINS, BASE_URL: "https://exporter-c.example.test",
                   WORKSPACE: "workspace-c", ACCESS_TOKEN: TOKEN}
        result, text = self.release(DEDICATED_HOST, release)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(DEDICATED_TOKEN, result.stdout + result.stderr)
        lines = text.splitlines()
        for key, value in release.items():
            self.assertEqual([line for line in lines if line.startswith(f"{key}=")], [f"{key}={value}"], key)
        for line in DEDICATED_HOST.splitlines()[1:4]:
            self.assertIn(line + "\n", text, "dedicated credentials are never cleared or replaced")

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
                               (WORKSPACE, "ws a"), (AU_ORIGINS, "https://only-one.example.test"),
                               (AU_ORIGINS, "https://a.example.test,https://b.example.test\nINJECTED=1"),
                               (AU_BUCKET, "Host_Bucket")):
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
