"""Single-use, CPU-only verifier. Input on stdin, one sanitised JPEG on stdout.

Frames and face descriptors never go into the Django cache, a file, or logs.
This checks motions and face continuity, not a person's legal identity.
"""

import base64
import io
import json
import math
import sys
from pathlib import Path

ASSETS = Path("/opt/wrapped")
MAX_JPEG = 96 * 1024
# Conservative compared with OpenCV's SFace LFW cosine example (0.363).
# Calibrate with consenting pilot participants before widening the rollout.
MIN_SIMILARITY = 0.47


class Rejected(ValueError):
    """Camera evidence did not pass verification."""


def measure(result, size):
    """Same coordinates as chat-face/v1/motion.mjs, independently measured."""
    if len(result.face_landmarks) != 1 or len(result.face_blendshapes) != 1:
        raise Rejected()
    points = result.face_landmarks[0]
    a, b, nose = points[33], points[263], points[1]
    if not all(0 < p.x < 1 and 0 < p.y < 1 for p in (a, b, nose)):
        raise Rejected()
    dx, dy = b.x - a.x, b.y - a.y
    span = math.hypot(dx, dy)
    if not (dx > 0 and span >= .08 and abs((a.x+b.x)/2 - .5) < .21 and abs((a.y+b.y)/2 - .46) < .26):
        raise Rejected()
    # Preserve the normalised framing gate above. For yaw, project in
    # actual pixels so head roll cannot count as a turn on a wide or tall frame.
    width, height = size
    dx, dy = dx * width, dy * height
    yaw = ((nose.x - a.x) * width * dx + (nose.y - a.y) * height * dy) / (dx**2 + dy**2) - .5
    scores = {s.category_name: s.score for s in result.face_blendshapes[0]}
    eyes = [scores.get("eyeBlink" + side, float("nan")) for side in ("Left", "Right")]
    if not math.isfinite(yaw) or not all(0 <= v <= 1 for v in eyes):
        raise Rejected()
    return yaw, max(eyes) < .30, min(eyes) > .36


def verify_motion(poses, target, blinks):
    """Allow small landmark differences between video and recompressed stills."""
    if target not in ("left", "right") or blinks not in (1, 2) or len(poses) != 3 + blinks * 2:
        raise Rejected()
    baseline, opened, _ = poses[0]
    swing = (poses[1][0] - baseline) * (1 if target == "left" else -1)
    if not (opened and abs(baseline) < .13 and .115 < swing < .46):
        raise Rejected()
    if not (poses[2][1] and abs(poses[2][0]) < .15 and abs(poses[2][0] - baseline) < .11):
        raise Rejected()
    for index, (yaw, opened, closed) in enumerate(poses[3:]):
        if abs(yaw - baseline) > .16 or not (opened if index % 2 else closed):
            raise Rejected()


def decode(value):
    from PIL import Image

    if not isinstance(value, str) or len(value) > 4 * ((MAX_JPEG + 2) // 3):
        raise Rejected()
    raw = base64.b64decode(value, validate=True)
    if len(raw) > MAX_JPEG:
        raise Rejected()
    with Image.open(io.BytesIO(raw), formats=["JPEG"]) as image:
        if min(image.size) < 160 or max(image.size) > 640:
            raise Rejected()
        return image.convert("RGB")


def descriptor(model, rgb, landmarks):
    import cv2
    import numpy as np

    # SFace's five-point alignment expects the two eye centres, nose, mouth corners.
    h, w = rgb.shape[:2]
    keypoints = []
    for group in ((33, 133), (362, 263), (1,), (61,), (291,)):
        x = sum(landmarks[i].x for i in group) / len(group)
        y = sum(landmarks[i].y for i in group) / len(group)
        if not (0 < x < 1 and 0 < y < 1):
            raise Rejected()
        keypoints.extend((x * w, y * h))
    box = np.array([0, 0, w, h, *keypoints, 1], dtype=np.float32)
    crop = model.alignCrop(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), box)
    return model.feature(crop).copy()


def verify_continuity(vectors, compare):
    """Compare every observed face to the actual frame being returned."""
    for vector in vectors:
        score = compare(vectors[2], vector)
        if not math.isfinite(score) or score < MIN_SIMILARITY:
            raise Rejected()


def verify(data, assets=ASSETS):
    import cv2
    import mediapipe as mp
    import numpy as np
    from mediapipe.tasks.python import vision

    frames, target, blinks = data["frames"], data["target"], data["blinks"]
    if blinks not in (1, 2) or len(frames) != 3 + blinks * 2:
        raise Rejected()
    cv2.setNumThreads(1)
    options = vision.FaceLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(assets / "face_landmarker.task")),
        num_faces=2, output_face_blendshapes=True,
    )
    model = cv2.FaceRecognizerSF.create(str(assets / "sface.onnx"), "")
    poses, vectors, seen = [], [], set()
    with vision.FaceLandmarker.create_from_options(options) as detector:
        for index, frame in enumerate(frames):
            image = decode(frame)
            pixels = image.tobytes()
            if pixels in seen or (index and image.size != size):
                raise Rejected()
            size = image.size
            seen.add(pixels)
            rgb = np.asarray(image)
            result = detector.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb))
            poses.append(measure(result, image.size))
            vectors.append(descriptor(model, rgb, result.face_landmarks[0]))
            if index == 2:
                selected = image
    verify_motion(poses, target, blinks)
    verify_continuity(vectors, lambda a, b: model.match(a, b, cv2.FaceRecognizerSF_FR_COSINE))
    # Re-encode the actual verified pixels. No client metadata or trailing bytes.
    out = io.BytesIO()
    selected.save(out, format="JPEG", quality=94)
    return out.getvalue()


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    try:
        sys.stdout.buffer.write(verify(json.load(sys.stdin.buffer)))
    except (ValueError, OSError, IndexError, TypeError, KeyError):
        sys.exit(2)
