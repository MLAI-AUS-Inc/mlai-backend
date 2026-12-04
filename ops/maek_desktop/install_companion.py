"""Stage the per-user macOS pilot. The owner loads the extension and pairs the tab in Chrome."""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile

SOURCE = Path(__file__).resolve().parent
SUPPORT = Path.home() / "Library/Application Support"
RELAY = SUPPORT / "MLAI/Maek Relay"
EXTENSION = SUPPORT / "MLAI/Maek Companion/extension"
HOST_NAME = "au.mlai.maek_companion"


def install(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staging:
        staging.write(data)
    try:
        os.chmod(staging.name, mode)
        os.replace(staging.name, path)
    finally:
        Path(staging.name).unlink(missing_ok=True)


def main():
    os.umask(0o077)
    manifest = (SOURCE / "extension/manifest.json").read_bytes()
    key = base64.b64decode(json.loads(manifest)["key"], validate=True)
    extension_id = hashlib.sha256(key).hexdigest()[:32].translate(
        str.maketrans("0123456789abcdef", "abcdefghijklmnop"))
    origin = f"chrome-extension://{extension_id}/"
    host = (SOURCE / "companion.py").read_bytes()
    if origin.encode() not in host:
        raise ValueError("The native host and extension do not match")
    config = {"name": HOST_NAME, "description": "MLAI paired Maek conversation",
              "path": str(RELAY / "companion.py"), "type": "stdio", "allowed_origins": [origin]}
    for name in ("profile.json", "ssh.conf"):
        if not (RELAY / name).is_file():
            raise ValueError("Finish pairing the MLAI installation with its private room first")
    registration = SUPPORT / "Google/Chrome/NativeMessagingHosts" / (HOST_NAME + ".json")
    if registration.exists() and json.loads(registration.read_bytes()) != config:
        raise ValueError("This native host name is already registered with different settings")
    install(RELAY / "companion.py", host, 0o700)
    for filename in ("worker.js", "popup.html", "popup.js"):
        install(EXTENSION / filename, (SOURCE / "extension" / filename).read_bytes(), 0o600)
    install(EXTENSION / "manifest.json", manifest, 0o600)
    install(registration, json.dumps(config, indent=2).encode(), 0o600)
    print(EXTENSION)


if __name__ == "__main__":
    main()
