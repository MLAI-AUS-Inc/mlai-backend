// MediaPipe coordinates are unmirrored. A positive nose offset points to
// the person's own left and is shown on the left of the mirrored preview.
export function measure(result) {
  if (result.faceLandmarks.length !== 1) return null;
  const points = result.faceLandmarks[0];
  const a = points[33],
    b = points[263],
    nose = points[1];
  const dx = b.x - a.x,
    dy = b.y - a.y;
  const scores = result.faceBlendshapes?.[0]?.categories;
  if (!scores || dx <= 0) return null;
  const blink = (side) =>
    scores.find((c) => c.categoryName === `eyeBlink${side}`)?.score ?? 0;
  const left = blink("Left"),
    right = blink("Right");
  return {
    yaw:
      ((nose.x - a.x) * dx + (nose.y - a.y) * dy) / (dx * dx + dy * dy) - 0.5,
    closed: Math.min(left, right) > 0.41,
    open: Math.max(left, right) < 0.26,
    x: (a.x + b.x) / 2,
    y: (a.y + b.y) / 2,
    width: Math.hypot(dx, dy),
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

// How long the tracker may lose the face before the check starts over.
// Long enough to ride out a dropped detection at the far end of a turn.
const LOST_MS = 1500;

/** Local face tracking state. Images and landmarks stay in this browser. */
export class MotionCheck {
  /**
   * `farthest` caps how far the turn may go before it stops counting, and
   * `straight` how far from the camera axis the return may finish. A face
   * outside either limit is still tracked: it waits instead of restarting.
   */
  constructor(
    random = crypto.getRandomValues(new Uint8Array(1))[0],
    { farthest = Infinity, straight = Infinity } = {},
  ) {
    this.left = Boolean(random & 1);
    this.count = random & 2 ? 2 : 1;
    this.farthest = farthest;
    this.straight = straight;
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

  update(face, now, multiple = false) {
    if (this.stage === 4) return this.instruction;
    if (
      (this.lastSeen !== null && now - this.lastSeen > LOST_MS) ||
      (this.started !== null && now - this.started > 25000) ||
      multiple
    )
      this.reset();
    // Only a missing face is a tracking gap. One that is turned, too far
    // away or off-centre is still the same person, so it just pauses the step.
    if (face) this.lastSeen = now;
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
    const offset = face.yaw - this.baseline;
    if (this.stage === 0) {
      this.hold(Math.abs(face.yaw) < 0.11 && face.open, now, 520);
      if (this.stage === 1) {
        this.started = now;
        this.baseline = face.yaw;
      }
    } else if (this.stage === 1) {
      const turn = this.left ? offset : -offset;
      // Past the limit, keep any hold under way but never finish on this
      // frame, so the turn is only ever taken within the limit.
      if (turn > this.farthest) return "Turn a little less";
      this.hold(turn > 0.135, now, 250);
    } else if (this.stage === 2) {
      this.hold(
        Math.abs(offset) < 0.085 &&
          Math.abs(face.yaw) < this.straight &&
          face.open,
        now,
        260,
      );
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
