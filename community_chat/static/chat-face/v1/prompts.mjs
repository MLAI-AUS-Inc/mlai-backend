import { MotionCheck } from "./motion.mjs";

/** Send only prompt transitions and relative times. Never serialize a detector result. */
export class PromptCheck {
  constructor(prompt, now) {
    this.motion = new MotionCheck(prompt.target === "left" ? 1 : 0);
    this.begin(prompt, now);
  }

  begin(prompt, now) {
    this.prompt = prompt;
    this.from = now;
    this.events = [];
    this.waiting = false;
    if (prompt.phase === "blink") {
      this.motion.count = this.motion.remaining = prompt.target;
      this.motion.lastSeen = now;
      this.motion.started = now;
    }
  }

  update(face, now, multiple) {
    if (this.waiting) return "Hold on…";
    const m = this.motion;
    const stage = m.stage;
    const remaining = m.remaining;
    const hint = m.update(face, now, multiple);
    if (m.stage < stage) {
      this.events = [];
      if (this.prompt.phase === "blink") {
        // Stop and get a fresh challenge if we lost the face after the turn.
        throw new Error("restart");
      }
    }
    const record = (name, when = now) =>
      this.events.push([name, Math.round(when - this.from)]);
    if (this.prompt.phase === "turn" && m.stage > stage) {
      record(m.stage === 2 ? this.prompt.target : "centre");
      this.waiting = m.stage === 3;
    } else if (this.prompt.phase === "blink" && m.remaining < remaining) {
      record("closed", this.closed);
      record("open");
      this.waiting = m.stage === 4;
    }
    this.closed = m.shut;
    return this.waiting ? "Hold on…" : hint;
  }

  response() {
    return { proof: this.prompt.proof, events: this.events };
  }
}
