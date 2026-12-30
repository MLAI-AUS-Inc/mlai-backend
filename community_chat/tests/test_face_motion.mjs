import { test } from "node:test";
import assert from "node:assert/strict";
import {
  measure,
  MotionCheck,
  shadesPose,
} from "../static/chat-face/v1/motion.mjs";

function sample(yaw = 0, left = 0, right = left) {
  const points = [];
  points[33] = { x: 0.4, y: 0.45 };
  points[263] = { x: 0.6, y: 0.45 };
  points[1] = { x: 0.5 + yaw * 0.2, y: 0.54 };
  const categories = [
    { categoryName: "eyeBlinkLeft", score: left },
    { categoryName: "eyeBlinkRight", score: right },
  ];
  return measure({
    faceLandmarks: [points],
    faceBlendshapes: [{ categories }],
  });
}

test("roll alone is not a turn in landscape or portrait camera pixels", () => {
  // The neutral nose displacement is perpendicular to the eyes in pixels.
  // Projecting normalised x and y directly gives +0.226 and -0.158 instead.
  for (const [ratio, dx, dy, x, y] of [
    [360 / 640, 0.18, 0.08, 0.4775, 0.62],
    [640 / 360, 0.16, 0.045, 0.46, 0.505],
  ]) {
    const points = [];
    points[33] = { x: 0.5 - dx / 2, y: 0.46 - dy / 2 };
    points[263] = { x: 0.5 + dx / 2, y: 0.46 + dy / 2 };
    const categories = ["Left", "Right"].map((side) => ({
      categoryName: "eyeBlink" + side,
      score: 0.05,
    }));
    const result = {
      faceLandmarks: [points],
      faceBlendshapes: [{ categories }],
    };
    for (const yaw of [0, -0.19, 0.19]) {
      points[1] = { x: x + yaw * dx, y: y + yaw * dy };
      assert.ok(Math.abs(measure(result, ratio).yaw - yaw) < 1e-6);
    }
    points[1].y = -0.01;
    assert.equal(measure(result, ratio), null);
    points[1].y = y;
    categories.pop();
    assert.equal(measure(result, ratio), null);
  }
});

for (const seed of [0, 1, 2, 3]) {
  test(
    "correct direction, return to centre and separate blinks for sequence " +
      seed,
    () => {
      const check = new MotionCheck(seed);
      const turn = seed & 1 ? 0.19 : -0.19;
      check.update(sample(), 0);
      check.update(sample(), 560);
      assert.equal(check.stage, 1);
      check.update(sample(-turn), 630);
      check.update(sample(-turn), 930);
      assert.equal(check.stage, 1);
      check.update(sample(turn), 1100);
      check.update(sample(turn), 1400);
      assert.equal(check.stage, 2);
      check.update(sample(), 1600);
      check.update(sample(), 1900);
      assert.equal(check.stage, 3);
      check.update(sample(), 2000);
      check.update(sample(0, 0.9, 0.04), 2100);
      check.update(sample(), 2200);
      assert.equal(check.remaining, check.count);
      check.update(sample(0, 0.95), 2300);
      check.update(sample(0, 0.95), 2370);
      check.update(sample(), 2430);
      if (seed & 2) {
        assert.equal(check.remaining, 1);
        check.update(sample(0, 0.94), 2600);
        check.update(sample(), 2690);
      }
      assert.equal(check.stage, 4);
      assert.equal(check.step, 3);
    },
  );
}
test("still images cannot complete a check and the challenge expires", () => {
  const check = new MotionCheck(0);
  for (let t = 0; t <= 25000; t += 100) check.update(sample(), t);
  assert.equal(check.stage, 1);
  check.update(sample(), 25630);
  assert.equal(check.stage, 0);
});
test("losing a face or finding a second face resets progress", () => {
  for (const many of [true, false]) {
    const check = new MotionCheck(1);
    check.update(sample(), 0);
    check.update(sample(), 560);
    assert.equal(check.stage, 1);
    check.update(null, many ? 600 : 1300, many);
    assert.equal(check.stage, 0);
  }
});
test("no eyes, no score or more than one face does not measure a blink", () => {
  assert.equal(measure({ faceLandmarks: [] }), null);
  assert.equal(measure({ faceLandmarks: [[], []] }), null);
  const points = Array(478).fill({ x: 0.5, y: 0.5 });
  assert.equal(measure({ faceLandmarks: [points] }), null);
});
function fit({ span = 320, depth = 0, nose = 0, tilt = 0, scale = 1 } = {}) {
  const points = {
    263: [-100, 0],
    33: [100, 0],
    454: [-span / 2, 16],
    234: [span / 2, 16],
    168: [nose, -12],
  };
  const at = (i) => {
    const [x, y] = points[i];
    return [
      400 + scale * (x * Math.cos(tilt) - y * Math.sin(tilt)),
      300 + scale * (x * Math.sin(tilt) + y * Math.cos(tilt)),
    ];
  };
  return shadesPose(at, depth * scale);
}

test("the inset lenses reach both temples even for the same eye spacing", () => {
  for (const span of [280, 320, 360]) {
    const [x, y, w, h, angle, bridge] = fit({ span });
    assert.deepEqual([x, y, angle, bridge], [400, 300, 0, 0]);
    // The 36-unit sprite has two inset units at either end.
    assert.ok(Math.abs((w * 32) / 36 - span) < span * 0.03);
    assert.ok(h >= span * 0.34 && h <= span * 0.36);
  }
});

test("rolling and moving closer scale both lenses around the eye line", () => {
  const [x, y, w, h, angle, bridge] = fit({ tilt: Math.PI / 4, scale: 1.5 });
  assert.deepEqual([x, y], [400, 300]);
  assert.ok(Math.abs(angle - Math.PI / 4) < 1e-6);
  assert.ok(Math.abs(w - fit()[2] * 1.5) < 1e-6);
  assert.ok(Math.abs(h - fit()[3] * 1.5) < 1e-6);
  assert.ok(Math.abs(bridge) < 1e-6);
});

test("turns narrow the frame and move the bridge without shrinking lens height", () => {
  const [, , width, height] = fit();
  for (const side of [-1, 1]) {
    const turn = { span: 256, depth: side * 192 };
    const [, , w, h, , bridge] = fit({ ...turn, nose: side * 18 });
    assert.ok(w < width);
    assert.equal(h, height);
    assert.equal(bridge, side * 18);
    assert.ok(Math.abs(fit({ ...turn, nose: side * 90 })[5]) <= w * 0.08);
  }
});

import { PromptCheck } from "../static/chat-face/v1/prompts.mjs";

for (const target of ["left", "right"]) {
  for (const count of [1, 2]) {
    test("server prompts " + target + " and " + count + " blink(s)", () => {
      const turn = target === "left" ? 0.19 : -0.19;
      const check = new PromptCheck({ phase: "turn", target, proof: "a" }, 0);
      for (const [time, yaw] of [
        [0, 0],
        [530, 0],
        [650, turn],
        [910, turn],
        [1020, 0],
        [1310, 0],
      ]) {
        check.update(sample(yaw), time, false);
      }
      assert.equal(check.waiting, true);
      assert.deepEqual(check.response(), {
        proof: "a",
        events: [
          ["centre", 530],
          [target, 910],
          ["centre", 1310],
        ],
      });
      check.begin({ phase: "blink", target: count, proof: "b" }, 2000);
      check.update(sample(), 2200);
      check.update(sample(0, 1), 2300);
      check.update(sample(), 2420);
      if (count === 2) {
        assert.equal(check.waiting, false);
        check.update(sample(0, 1), 2750);
        check.update(sample(), 2850);
      }
      assert.equal(check.waiting, true);
      assert.deepEqual(check.response(), {
        proof: "b",
        events: [
          ["closed", 300],
          ["open", 420],
          ["closed", 750],
          ["open", 850],
        ].slice(0, 2 * count),
      });
    });
  }
}
