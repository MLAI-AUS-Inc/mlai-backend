"""Fetch the Apache-2.0 SFace weights and their licence for the isolated verifier."""

import hashlib
from pathlib import Path
from urllib.request import urlopen

PATH = "opencv/opencv_zoo/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_recognition_sface/"


def fetch(url, name, digest):
    with urlopen(url, timeout=90) as response:
        data = response.read(40 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Wrapped model integrity check failed")
    Path("/opt/wrapped", name).write_bytes(data)


if __name__ == "__main__":
    fetch("https://media.githubusercontent.com/media/" + PATH + "face_recognition_sface_2021dec.onnx",
          "sface.onnx", "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79")
    fetch("https://raw.githubusercontent.com/" + PATH + "LICENSE",
          "SFace-LICENSE", "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30")
