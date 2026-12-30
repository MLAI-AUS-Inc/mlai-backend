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
    check.update(null, many ? 600 : 2100, many);
    assert.equal(check.stage, 0);
  }
});

// Wrapped's limits: no full profiles, and a portrait close to straight on.
const wrapped = { farthest: 0.4, straight: 0.12 };

/** Play [ms, yaw] segments at 30 fps, easing linearly from the previous yaw. */
function play(check, segments, { from = 0, yaw = 0, gap = () => false } = {}) {
  let now = from;
  for (const [ms, to] of segments) {
    const start = yaw;
    for (let t = 33; t <= ms; t += 33) {
      now += 33;
      yaw = start + ((to - start) * t) / ms;
      check.update(gap(now) ? null : sample(yaw), now);
    }
  }
  return now;
}

for (const side of ["right", "left"]) {
  const sign = side === "left" ? 1 : -1;
  const turn = (yaw) => sign * yaw;
  const facing = (check) => play(check, [[600, 0]]);

  test(`a natural ${side} turn held while the member reacts does not restart`, () => {
    for (const options of [wrapped, {}]) {
      const check = new MotionCheck(side === "left" ? 1 : 0, options);
      const now = facing(check);
      assert.equal(check.stage, 1);
      // Ease into a 30° turn, then keep it for a normal reaction time after
      // the prompt changes before coming back.
      play(check, [[300, turn(0.3)], [800, turn(0.3)]], { from: now });
      assert.equal(check.stage, 2);
      assert.equal(check.instruction, "Face forward again");
      play(check, [[350, 0], [400, 0]], { from: now + 1100, yaw: turn(0.3) });
      assert.equal(check.stage, 3);
    }
  });

  test(`turning ${side} past the limit waits instead of restarting`, () => {
    const check = new MotionCheck(side === "left" ? 1 : 0, wrapped);
    let now = facing(check);
    now = play(check, [[300, turn(0.5)], [1200, turn(0.5)]], { from: now });
    assert.equal(check.stage, 1);
    assert.equal(check.update(sample(turn(0.5)), now + 33), "Turn a little less");
    // The first frame back within the limit completes the hold under way.
    check.update(sample(turn(0.38)), now + 66);
    assert.equal(check.stage, 2);
  });

  test(`a ${side} turn that only ever overshoots never counts`, () => {
    const check = new MotionCheck(side === "left" ? 1 : 0, wrapped);
    const now = facing(check);
    for (let t = 33; t <= 2000; t += 33)
      check.update(sample(turn(0.55)), now + t);
    assert.equal(check.stage, 1);
  });

  test(`a brief tracking loss during a ${side} turn pauses, a long one restarts`, () => {
    for (const [lost, stage] of [
      [900, 3],
      [1800, 0],
    ]) {
      const check = new MotionCheck(side === "left" ? 1 : 0, wrapped);
      const now = facing(check);
      const gap = (t) => t > now + 300 && t <= now + 300 + lost;
      const end = play(check, [[300, turn(0.3)], [lost + 400, turn(0.3)]], {
        from: now,
        gap,
      });
      play(check, [[350, 0], [400, 0]], { from: end, yaw: turn(0.3) });
      assert.equal(check.stage, stage, `lost for ${lost}ms`);
    }
  });

  test(`a face that leaves the frame guide while turned ${side} is not a lost face`, () => {
    const check = new MotionCheck(side === "left" ? 1 : 0, wrapped);
    let now = facing(check);
    now = play(check, [[300, turn(0.3)]], { from: now });
    const far = { ...sample(turn(0.3)), width: 0.07 };
    for (let t = 33; t <= 1500; t += 33)
      assert.equal(check.update(far, now + t), "Come a little closer");
    assert.equal(check.stage, 1);
    play(check, [[300, turn(0.3)]], { from: now + 1500, yaw: turn(0.3) });
    assert.equal(check.stage, 2);
  });
}

test("the return must finish close to straight on, not just near the baseline", () => {
  const check = new MotionCheck(0, wrapped);
  check.update(sample(0.1), 0);
  check.update(sample(0.1), 560);
  assert.equal(check.stage, 1);
  play(check, [[300, -0.1], [300, -0.1]], { from: 560, yaw: 0.1 });
  assert.equal(check.stage, 2);
  // Within 0.085 of the baseline, but 0.17 off the camera axis.
  for (let t = 33; t <= 2000; t += 33) check.update(sample(0.17), 1160 + t);
  assert.equal(check.stage, 2);
  play(check, [[100, 0.1], [300, 0.1]], { from: 3160, yaw: 0.17 });
  assert.equal(check.stage, 3);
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
