"""Build the self-hosted Face Landmarker bundle from integrity-pinned releases."""

import hashlib
import io
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

VISION = (
    "https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-1.4.0.tgz",
    "90c7f13f997d961821da79409f9bfa4c943641e5786d2142da26970a74adfae1",
)
MODEL = (
    "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task",
    "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff",
)


def fetch(url, expected):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read(32 * 1024 * 1024)
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"Asset integrity check failed for {url}")
    return data


def build(destination):
    (destination / "wasm").mkdir(exist_ok=True, parents=True)
    files = ["vision_bundle.mjs", "LICENSE", "NOTICE"]
    for base in ("vision_wasm_internal", "vision_wasm_module_internal"):
        files.extend((f"wasm/{base}.js", f"wasm/{base}.wasm"))
    with tarfile.open(fileobj=io.BytesIO(fetch(*VISION)), mode="r:gz") as archive:
        for name in files:
            with archive.extractfile("package/" + name) as source:
                (destination / name).write_bytes(source.read())
    (destination / "face_landmarker.task").write_bytes(fetch(*MODEL))


if __name__ == "__main__":
    build(Path(sys.argv[1]))
