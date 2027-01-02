// MediaPipe coordinates are unmirrored. A positive nose offset points to
// the person's own left and is shown on the left of the mirrored preview.
export function measure(result, heightOverWidth = 1) {
  if (result.faceLandmarks.length !== 1 || result.faceBlendshapes?.length !== 1)
    return null;
  const points = result.faceLandmarks[0];
  const a = points[33],
    b = points[263],
    nose = points[1];
  const visible = (v) => Number.isFinite(v) && v > 0 && v < 1;
  if (![a, b, nose].every((p) => p && visible(p.x) && visible(p.y))) return null;
  // Landmarks use fractions of different dimensions. Project in units
  // of frame width so rolling the head doesn't look like yaw.
  const dx = b.x - a.x,
    dy = (b.y - a.y) * heightOverWidth;
  const scores = result.faceBlendshapes[0]?.categories;
  if (!Array.isArray(scores) || dx <= 0) return null;
  const blink = (side) =>
    scores.find((c) => c.categoryName === `eyeBlink${side}`)?.score;
  const left = blink("Left"),
    right = blink("Right");
  if (![left, right].every((v) => Number.isFinite(v) && v >= 0 && v <= 1))
    return null;
  const yaw =
    ((nose.x - a.x) * dx + (nose.y - a.y) * heightOverWidth * dy) /
      (dx * dx + dy * dy) -
    0.5;
  if (!Number.isFinite(yaw)) return null;
  return {
    yaw,
    closed: Math.min(left, right) > 0.41,
    open: Math.max(left, right) < 0.26,
    x: (a.x + b.x) / 2,
    y: (a.y + b.y) / 2,
    width: Math.hypot(dx, b.y - a.y),
  };
}

/** Fit the frames along the eye line in mirrored canvas pixels. */
export function shadesPose(at, templeDepth) {
  const [lx, ly] = at(263);
  const [rx, ry] = at(33);
  const x = (lx + rx) / 2;
  const y = (ly + ry) / 2;
  const angle = Math.atan2(ry - ly, rx - lx);
  const cos = Math.cos(angle);
  const sin = Math.sin(angle);
  const along = ([px, py]) => (px - x) * cos + (py - y) * sin;

  // Let the top bar overhang each temple by 5% so the inset lenses
  // cover the full face. Turning shortens the bar, not the lens height.
  const span = along(at(234)) - along(at(454));
  const faceWidth = Math.hypot(span, templeDepth);
  const width = 1.1 * Math.max(span, faceWidth * 0.45);
  const height = faceWidth * 0.35;

  // Split at the nose root. Limit the asymmetry near profile, where
  // the tracker has to estimate the hidden eye.
  const limit = width * 0.08;
  const bridge = Math.max(-limit, Math.min(limit, along(at(168))));
  return [x, y, width, height, angle, bridge];
}

/** Local face tracking state. Images and landmarks stay in this browser. */
export class MotionCheck {
  constructor(random = crypto.getRandomValues(new Uint8Array(1))[0]) {
    this.left = Boolean(random & 1);
    this.count = random & 2 ? 2 : 1;
    this.reset();
  }

  reset() {
    this.stage = 0;
    this.since = this.lastSeen = this.started = this.shut = null;
    this.ready = false;
    this.remaining = this.count;
    this.baseline = 0;
  }

  get instruction() {
    switch (this.stage) {
      case 0:
        return "Look straight ahead";
      case 1:
        return this.left ? "← Turn to your left" : "Turn to your right →";
      case 2:
        return "Face forward again";
      case 3:
        return this.remaining === 2 ? "Blink twice" : "Blink once";
      default:
        return "Looking good!";
    }
  }

  get step() {
    return [0, 1, 1, 2, 3][this.stage];
  }

  hold(matches, now, duration) {
    if (!matches) this.since = null;
    else if (this.since === null) this.since = now;
    else if (now - this.since >= duration) {
      this.since = null;
      this.stage++;
    }
  }

  update(face, now, multiple = false, holdHint = null) {
    if (this.stage === 4) return this.instruction;
    if (
      (this.lastSeen !== null && now - this.lastSeen > 650) ||
      (this.started !== null && now - this.started > 25000) ||
      multiple
    )
      this.reset();
    if (
      !face ||
      face.width < 0.085 ||
      Math.abs(face.x - 0.5) > 0.19 ||
      Math.abs(face.y - 0.46) > 0.24
    ) {
      this.since = this.shut = null;
      this.ready = false;
      if (multiple) return "One person at a time";
      if (!face) return "Bring your face into view";
      return face.width < 0.085 ? "Come a little closer" : "Centre your face";
    }
    this.lastSeen = now;
    // A tracked face can be outside the capture range. Interrupt the hold,
    // not tracking. Discard a stale hint if the challenge just reset.
    if (holdHint && this.stage !== 0) {
      this.since = null;
      return holdHint;
    }
    const offset = face.yaw - this.baseline;
    if (this.stage === 0) {
      this.hold(Math.abs(face.yaw) < 0.11 && face.open, now, 520);
      if (this.stage === 1) {
        this.started = now;
        this.baseline = face.yaw;
      }
    } else if (this.stage === 1) {
      this.hold((this.left ? offset : -offset) > 0.135, now, 250);
    } else if (this.stage === 2) {
      this.hold(Math.abs(offset) < 0.085 && face.open, now, 260);
    } else if (Math.abs(offset) > 0.14) {
      this.shut = null;
      this.ready = false;
      return "Face forward again";
    } else if (face.open) {
      if (this.shut !== null && now - this.shut < 950 && --this.remaining === 0)
        this.stage++;
      this.shut = null;
      this.ready = true;
    } else if (face.closed && this.ready && this.shut === null) {
      this.shut = now;
      this.ready = false;
    }
    return this.instruction;
  }
}
