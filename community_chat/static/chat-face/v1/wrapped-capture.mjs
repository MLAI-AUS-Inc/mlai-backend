import { MotionCheck, measure } from "./motion.mjs";

// Keep exactly the unmirrored pixels the tracker saw. Never encode the
// presentation canvas, which includes the mirrored preview and pixel shades.
function jpeg(source) {
  const prefix = "data:image/jpeg;base64,";
  for (const quality of [0.9, 0.78, 0.64, 0.48]) {
    const encoded = source.toDataURL("image/jpeg", quality);
    if (!encoded.startsWith(prefix)) break;
    const value = encoded.slice(prefix.length);
    const padding = value.endsWith("==") ? 2 : value.endsWith("=") ? 1 : 0;
    const bytes = (value.length * 3) / 4 - padding;
    if (bytes > 0 && bytes <= 96 * 1024) return value;
  }
  throw new Error("encoding");
}

// Favour strong edges around the eyes and nose during the forward hold.
// Restrict the sample to the face so a detailed background doesn't win.
function sharpness(source, face) {
  const size = Math.round(face.width * source.width);
  const x = Math.round(face.x * source.width - size / 2);
  const y = Math.round(face.y * source.height - size / 4);
  const { data } = source.getContext("2d").getImageData(x, y, size, size);
  let score = 0;
  for (let row = 1; row < size; row += 2) {
    for (let col = 1; col < size; col += 2) {
      const i = (row * size + col) * 4 + 1;
      score +=
        Math.abs(data[i] - data[i - 4]) +
        Math.abs(data[i] - data[i - size * 4]);
    }
  }
  return score / (size * size);
}

/** Select a frame at each transition of the shared signup motion tracker. */
export class WrappedCapture {
  constructor({ target, blinks }) {
    this.motion = new MotionCheck(target === "left" ? 1 : 0);
    this.motion.count = this.motion.remaining = blinks;
    this.portrait = document.createElement("canvas");
    this.clear();
  }

  clear() {
    this.frames = [];
    this.portrait.width = 0;
    this.best = -1;
    this.closed = null;
    this.depth = 0;
    this.motion.reset();
  }

  observe(source, result, now) {
    const face = measure(result, source.height / source.width);
    const m = this.motion;
    const { stage, remaining } = m;
    // A profile or a slow return to centre is still an observation. Never
    // sample it, but don't turn a visible face into a tracking gap either.
    let holdHint = null;
    if (stage === 1 && face) {
      const swing = (face.yaw - m.baseline) * (m.left ? 1 : -1);
      if (swing > 0.4) holdHint = "Turn a little less";
    }
    if (stage === 2 && face && Math.abs(face.yaw) > 0.12)
      holdHint = "Face forward again";
    const hint = m.update(face, now, result.faceLandmarks.length > 1, holdHint);
    if (m.stage < stage) {
      // Another face, a tracking gap or a timeout invalidates the entire burst.
      this.clear();
      return hint;
    }
    if (stage < 2 && m.stage > stage) this.frames.push(jpeg(source));
    if (stage === 2) {
      if (m.since === null && m.stage === 2) {
        // Never use an image from an interrupted hold.
        this.best = -1;
        this.portrait.width = 0;
      } else {
        const score = sharpness(source, face);
        if (score > this.best) {
          this.best = score;
          this.portrait.width = source.width;
          this.portrait.height = source.height;
          this.portrait.getContext("2d").drawImage(source, 0, 0);
        }
        if (m.stage === 3) {
          this.frames.push(jpeg(this.portrait));
          this.portrait.width = 0;
        }
      }
    }
    if (stage === 3) {
      if (m.remaining < remaining) {
        if (!this.closed) throw new Error("blink");
        this.frames.push(this.closed, jpeg(source));
      }
      if (m.shut === null) {
        this.closed = null;
        this.depth = 0;
      } else if (face?.closed) {
        // Pick the most fully closed eyes, not the start of the blink.
        const depth = Math.min(
          ...result.faceBlendshapes[0].categories
            .filter(({ categoryName }) =>
              ["eyeBlinkLeft", "eyeBlinkRight"].includes(categoryName),
            )
            .map(({ score }) => score),
        );
        if (depth > this.depth) {
          this.closed = jpeg(source);
          this.depth = depth;
        }
      }
    }
    return hint;
  }
}
