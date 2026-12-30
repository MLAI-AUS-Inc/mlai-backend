/** Exercise the shipped controller with a synthetic camera. No member data, network or browser permissions. */
import assert from "node:assert/strict";
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";

const flush = () => new Promise((resolve) => setImmediate(resolve));

async function browser(
  t,
  {
    ticket = "t".repeat(43),
    target = "left",
    blinks = 1,
    secondsLeft = 300,
    closeTab = false,
    consentVersion = "wrapped-au-3",
    upload,
    denied,
    stalled,
    pending,
    invalid,
    stepError,
    large,
    missing,
    drop,
  } = {},
) {
  const dir = await mkdtemp(join(tmpdir(), "wrapped-camera-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  for (const name of [
    "wrapped-camera.mjs",
    "wrapped-capture.mjs",
    "motion.mjs",
  ]) {
    await cp(
      new URL("../static/chat-face/v1/" + name, import.meta.url),
      join(dir, name),
    );
  }
  await mkdir(join(dir, "vendor"));
  await writeFile(
    join(dir, "vendor/vision_bundle.mjs"),
    `
    export const FilesetResolver = { forVisionTasks: async () => ({}) };
    export const FaceLandmarker = {
      createFromOptions: async (_, opts) => {
        if (opts.numFaces !== 2 || opts.runningMode !== "VIDEO") throw Error("wrong options");
        return { detectForVideo: c => c.result, close() {} };
      },
    };
  `,
  );

  function install(key, value) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true });
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, key, previous);
      else delete globalThis[key];
    });
  }

  const nodes = {},
    handlers = {},
    requests = [],
    tracks = [],
    canvases = [];
  const deadlines = new Map(),
    frames = new Map();
  let id = 0,
    now = 0,
    opened = 0;
  let ready;
  const loaded = new Promise((resolve) => {
    ready = resolve;
  });
  const el = (key) =>
    (nodes[key] ??= {
      hidden: false,
      textContent: "",
      classList: { toggle() {} },
      setAttribute() {},
      removeAttribute() {},
      scrollIntoView() {},
      addEventListener: (name, fn) => {
        handlers[key + name] = fn;
      },
    });
  Object.defineProperty(el("#action"), "textContent", {
    set(label) {
      this.label = label;
      if (label || el("#title").textContent !== "Preparing your camera check…")
        ready();
    },
    get() {
      return this.label;
    },
  });
  Object.assign(el("#example"), {
    open: false,
    showModal() {
      this.open = true;
    },
    close() {
      this.open = false;
      handlers["#exampleclose"]();
    },
  });
  Object.assign(el("#example-video"), {
    paused: true,
    async play() {
      this.paused = false;
    },
    pause() {
      this.paused = true;
    },
  });
  const video = Object.assign(el("#camera-video"), {
    videoWidth: 1440,
    videoHeight: 1080,
    readyState: 2,
    currentTime: 0,
    result: { faceLandmarks: [] },
    play: () => (stalled ? new Promise(() => {}) : Promise.resolve()),
  });
  const canvas = () => {
    const c = {
      getContext: () => ({
        drawImage(source) {
          c.result = source.result;
          c.label = source.label;
        },
        getImageData() {
          return {
            data: new Uint8Array(4 * 128 * 128).map((_, i) =>
              c.label === "sharp" ? (i % 13) * 17 : 0,
            ),
          };
        },
        setTransform() {},
        resetTransform() {},
        save() {},
        restore() {},
        translate() {},
        rotate() {},
      }),
      toDataURL(type, quality) {
        assert.equal(type, "image/jpeg");
        const landscape = video.videoWidth > video.videoHeight;
        assert.equal(c.width, landscape ? 640 : 480);
        assert.equal(c.height, landscape ? 480 : 640);
        return (
          "data:image/jpeg;base64," +
          (large || quality > 0.8 ? "A".repeat(131076) : btoa(c.label))
        );
      },
    };
    canvases.push(c);
    return c;
  };
  nodes.canvas = Object.assign(canvas(), {
    toDataURL() {
      throw new Error("must never send the preview");
    },
  });
  install("window", el("window"));
  let closed = 0;
  window.close = () => closed++;
  install("document", {
    ...el("document"),
    querySelector: el,
    querySelectorAll: () => [el("1"), el("2"), el("3")],
    createElement: canvas,
  });
  install("location", { hash: "#" + ticket, pathname: "/wrapped/camera/" });
  install("history", {
    replaceState(_, __, url) {
      assert.equal(url, location.pathname);
      location.hash = "";
    },
  });
  install(
    "Image",
    class {
      naturalWidth = 360;
    },
  );
  install("navigator", {
    mediaDevices: {
      getUserMedia: async (options) => {
        opened++;
        assert.equal(options.audio, false);
        assert.equal(options.video.facingMode, "user");
        if (denied)
          throw Object.assign(new Error(), { name: "NotAllowedError" });
        if (pending) await pending;
        const track = {
          stopped: false,
          stop() {
            this.stopped = true;
          },
        };
        tracks.push(track);
        return { active: true, getTracks: () => [track] };
      },
    },
  });
  install("performance", { now: () => now });
  install("setTimeout", (fn, ms) => {
    deadlines.set(++id, { fn, due: now + ms });
    return id;
  });
  install("clearTimeout", (key) => deadlines.delete(key));
  install("requestAnimationFrame", (fn) => {
    frames.set(++id, fn);
    return id;
  });
  install("cancelAnimationFrame", (key) => frames.delete(key));
  install("fetch", async (url, options) => {
    assert.equal(url, "./step/");
    assert.equal(options.credentials, "omit");
    assert.equal(options.redirect, "error");
    assert.equal(options.cache, "no-store");
    assert.equal(options.referrerPolicy, "strict-origin");
    assert.equal(location.hash, "");
    const payload = JSON.parse(options.body);
    requests.push(payload);
    if (payload.frames)
      assert.ok(tracks.at(-1)?.stopped, "camera must stop before upload");
    if (payload.frames && upload) await upload;
    if (payload.frames && drop) throw new TypeError("connection lost");
    if (stepError && (payload.frames || stepError.onLoad))
      return {
        ok: false,
        status: stepError.status,
        json: async () => ({ error: stepError.code, detail: "internal" }),
      };
    if (invalid)
      return {
        ok: false,
        status: 400,
        json: async () => ({ error: "invalid" }),
      };
    return {
      ok: true,
      json: async () =>
        payload.frames
          ? { complete: !missing, close_tab: closeTab }
          : {
              member: "Ada",
              year: 2026,
              proof: "challenge",
              seconds_left: secondsLeft,
              consent_version: consentVersion,
              target,
              blinks,
            },
    };
  });
  await import(pathToFileURL(join(dir, "wrapped-camera.mjs")));
  await loaded;

  async function advance(ms, label, yaw = 0, blink = 0, multiple = false) {
    now += ms;
    for (const [key, { fn, due }] of [...deadlines])
      if (now >= due && deadlines.delete(key)) fn();
    const points = Array.from({ length: 478 }, () => ({
      x: 0.5,
      y: 0.5,
      z: 0,
    }));
    points[33].x = 0.4;
    points[263].x = 0.6;
    points[1].x = 0.5 + 0.2 * yaw;
    points[234].x = 0.3;
    points[454].x = 0.7;
    video.result = {
      faceLandmarks: yaw === null ? [] : multiple ? [points, points] : [points],
      faceBlendshapes: [
        {
          categories: ["Left", "Right"].map((side) => ({
            categoryName: "eyeBlink" + side,
            score: blink,
          })),
        },
      ],
    };
    video.label = label;
    video.currentTime = now / 1000;
    for (const [key, fn] of [...frames]) if (frames.delete(key)) fn();
    await flush();
  }
  async function centre() {
    await advance(20, "initial");
    await advance(530, "centre");
  }
  async function complete(beforeLast) {
    await centre();
    const angle = target === "left" ? 0.2 : -0.2;
    await advance(120, "turning", angle);
    await advance(300, "turned", angle);
    await advance(150, "sharp");
    await advance(270, "blurred");
    await advance(80, "ready");
    for (let i = 0; i < blinks; i++) {
      await advance(120, "partly", 0, 0.5);
      await advance(40, "closed" + i, 0, 0.95);
      if (i === blinks - 1 && beforeLast) await beforeLast();
      await advance(80, "open" + i);
    }
  }
  const click = (key = "#action") => handlers[key + "click"]();
  return {
    el,
    advance,
    centre,
    complete,
    click,
    handlers,
    requests,
    tracks,
    canvases,
    opened: () => opened,
    closed: () => closed,
  };
}

test("playing the illustrated example neither starts the camera nor submits consent", async (t) => {
  const { el, click, opened, requests, handlers } = await browser(t);
  const example = el("#example");
  const video = el("#example-video");
  await click("#play-example");
  assert.equal(example.open, true);
  assert.equal(video.paused, false);
  await click();
  assert.equal(opened(), 0);
  await click("#close-example");
  assert.equal(example.open, false);
  assert.equal(video.paused, true);
  await click("#play-example");
  example.close(); // Native escape/back dismissal.
  assert.equal(video.paused, true);
  await click("#play-example");
  document.hidden = true;
  handlers.documentvisibilitychange();
  assert.equal(example.open, false);
  assert.equal(video.paused, true);
  assert.equal(opened(), 0);
  assert.deepEqual(requests, [{ ticket: "t".repeat(43) }]);
  document.hidden = false;
  await click();
  assert.equal(opened(), 1);
  await click("#play-example");
  assert.equal(example.open, false);
  await click("#stop");
});

test("an expired camera link closes the example and prevents capture", async (t) => {
  const { el, click, opened, advance } = await browser(t, { secondsLeft: 2 });
  await click("#play-example");
  await advance(2100);
  assert.equal(el("#example").open, false);
  assert.equal(el("#example-video").paused, true);
  assert.equal(el("#action").hidden, true);
  await click();
  assert.equal(opened(), 0);
});

test("only a successful web check closes the temporary camera tab", async (t) => {
  const web = await browser(t, { closeTab: true });
  await web.click();
  assert.equal(web.closed(), 0);
  await web.complete();
  assert.equal(web.closed(), 1);
});

for (const [target, blinks] of [
  ["left", 1],
  ["right", 2],
]) {
  test(`one start automatically submits only after ${target} turn, ${blinks} blink(s)`, async (t) => {
    const { el, click, complete, requests, tracks, opened, canvases, closed } =
      await browser(t, { target, blinks });
    t.after(() => assert.equal(closed(), 0));
    assert.equal(opened(), 0);
    assert.equal(el("#member").textContent, "Ada");
    assert.match(
      el("#body").textContent,
      /2026 MLAI event memories.*personal highlight video/,
    );
    assert.equal(el("#count").textContent, 3 + blinks * 2);
    assert.equal(el("#privacy").hidden, false);
    assert.equal(el("#notice").hidden, false);
    assert.equal(el("#action").textContent, "Start camera & make my Wrapped");
    await click();
    await complete(async () => {
      assert.deepEqual(requests, [{ ticket: "t".repeat(43) }]);
      assert.equal(el("#stop").hidden, false);
      assert.equal(el("#action").hidden, true);
      await click();
      assert.equal(opened(), 1);
    });
    const expected = ["centre", "turned", "sharp", "closed0", "open0"];
    if (blinks === 2) expected.push("closed1", "open1");
    assert.deepEqual(requests[1], {
      ticket: "t".repeat(43),
      proof: "challenge",
      consent: true,
      frames: expected.map((s) => btoa(s)),
    });
    assert.ok(tracks[0].stopped);
    assert.equal(el("#title").textContent, "Camera check complete.");
    assert.match(el("#body").textContent, /progress/);
    assert.equal(el("canvas").width, 0);
    assert.ok(canvases.every((c) => !c.width));
    await click();
    assert.equal(requests.length, 2);
  });
}

test("cancel just before the last frame discards everything and requires another start", async (t) => {
  const { click, complete, el, tracks, requests } = await browser(t);
  await click();
  await complete(() => click("#stop"));
  assert.equal(el("canvas").width, 0);
  assert.equal(requests.length, 1);
  assert.ok(tracks[0].stopped);
  assert.equal(el("#action").textContent, "Start camera & make my Wrapped");
  assert.equal(el("#privacy").hidden, false);
  await complete();
  assert.equal(requests.length, 1);
  await click();
  await complete();
  assert.equal(tracks.length, 2);
  assert.equal(requests.length, 2);
  assert.equal(el("#title").textContent, "Camera check complete.");
});

for (const target of ["left", "right"]) {
  const sign = target === "left" ? 1 : -1;
  test(`holding a ${target} turn while reading the cue keeps the burst`, async (t) => {
    const { click, advance, el, requests } = await browser(t, { target });
    await click();
    // Slightly off-axis neutral. The raw nose moves opposite the preview.
    const baseline = -0.05 * sign;
    await advance(30, "start", baseline);
    await advance(530, "centre", baseline);
    assert.match(el("#cue").textContent, new RegExp(target));
    await advance(90, "wrong", -0.21 * sign);
    await advance(400, "wrong", -0.22 * sign);
    assert.match(el("#cue").textContent, new RegExp(target));
    await advance(110, "slow", 0.06 * sign);
    await advance(150, "turn", 0.16 * sign);
    await advance(280, "turned", 0.18 * sign);
    for (const elapsed of [110, 330, 300, 440, 170]) {
      await advance(elapsed, "held", 0.2 * sign);
      assert.equal(el("#cue").textContent, "Face forward again");
      assert.equal(el("#title").textContent, el("#cue").textContent);
    }
    await advance(90, "interrupted", baseline);
    await advance(180, "still turning", 0.19 * sign);
    await advance(200, "portrait", baseline);
    assert.equal(el("#cue").textContent, "Face forward again");
    await advance(280, "portrait", baseline);
    assert.equal(el("#cue").textContent, "Blink once");
    await advance(60, "ready", baseline);
    await advance(80, "blink", baseline, 0.9);
    await advance(80, "open", baseline);
    assert.deepEqual(requests[1].frames.map(atob), [
      "centre",
      "turned",
      "portrait",
      "blink",
      "open",
    ]);
  });

  test(`a fast ${target} overshoot is tracked but cannot end the turn hold`, async (t) => {
    const { click, centre, advance, el, requests } = await browser(t, {
      target,
    });
    await click();
    await centre();
    await advance(60, "too brief", 0.2 * sign);
    for (let i = 0; i < 4; i++) {
      await advance(240, "profile", 0.44 * sign);
      assert.equal(el("#cue").textContent, "Turn a little less");
    }
    await advance(80, "back in range", 0.24 * sign);
    await advance(180, "still too brief", 0.21 * sign);
    assert.notEqual(el("#cue").textContent, "Face forward again");
    await advance(80, "held", 0.21 * sign);
    assert.equal(el("#cue").textContent, "Face forward again");
    assert.equal(requests.length, 1);
  });
}

for (const mode of ["gap", "no face", "invalid pose", "timeout"]) {
  test(`${mode} still discards the old turn before retry`, async (t) => {
    const { click, centre, advance, el, requests, complete } = await browser(t);
    await click();
    await centre();
    await advance(100, "first", 0.2);
    await advance(270, "stale", 0.2);
    if (mode === "gap") await advance(660, "late", 0.2);
    if (mode === "no face" || mode === "invalid pose") {
      for (let i = 0; i < 4; i++)
        await advance(200, "lost", mode === "no face" ? null : NaN);
    }
    if (mode === "timeout") {
      for (let i = 0; i < 50; i++) await advance(500, "held", 0.2);
    }
    await advance(50, "after reset");
    assert.equal(el("#cue").textContent, "Look straight ahead");
    assert.equal(requests.length, 1);
    await complete();
    assert.deepEqual(requests[1].frames.map(atob), [
      "centre",
      "turned",
      "sharp",
      "closed0",
      "open0",
    ]);
  });
}

test("a rotated camera recalibrates and never mixes frame sizes", async (t) => {
  const { click, centre, advance, el, complete, requests } = await browser(t);
  await click();
  await centre();
  await advance(120, "turn", 0.2);
  await advance(260, "old size", 0.2);
  Object.assign(el("#camera-video"), { videoWidth: 1080, videoHeight: 1440 });
  await advance(120, "rotated");
  assert.equal(el("#cue").textContent, "Look straight ahead");
  await complete();
  assert.deepEqual(requests[1].frames.map(atob), [
    "centre",
    "turned",
    "sharp",
    "closed0",
    "open0",
  ]);
});

test("a second face resets even a partly completed burst", async (t) => {
  const { click, centre, advance, complete, el, requests } = await browser(t);
  await click();
  await centre();
  await advance(100, "other", 0, 0, true);
  assert.equal(el("#cue").textContent, "One person at a time");
  assert.equal(requests.length, 1);
  await complete();
  assert.equal(requests[1].frames.length, 5);
});

test("no ticket or expired ticket never opens a camera", async (t) => {
  for (const options of [
    { ticket: "" },
    { ticket: "bad-link" },
    { invalid: true },
  ]) {
    await t.test(JSON.stringify(options), async (st) => {
      const { opened, el, click, requests } = await browser(st, options);
      await click();
      assert.equal(opened(), 0);
      assert.equal(el("#action").hidden, true);
      assert.equal(requests.length, options.invalid ? 1 : 0);
    });
  }
});

test("a camera permission granted after cancellation cannot start capture", async (t) => {
  let grant;
  const pending = new Promise((resolve) => {
    grant = resolve;
  });
  const { click, tracks, requests } = await browser(t, { pending });
  const starting = click();
  await click("#stop");
  grant();
  await starting;
  assert.equal(tracks[0].stopped, true);
  assert.equal(requests.length, 1);
});

for (const mode of [
  "denied",
  "stalled",
  "large",
  "background",
  "hidden before final frame",
  "timeout",
]) {
  test(mode + " clears the camera and never transmits a frame", async (t) => {
    const { click, tracks, requests, advance, handlers, el, complete } =
      await browser(t, { [mode]: true });
    void click();
    await flush();
    if (mode === "stalled") await advance(16000);
    if (mode === "large") await complete();
    if (mode === "timeout") await advance(61000);
    if (mode === "background") {
      document.hidden = true;
      handlers.documentvisibilitychange();
    }
    if (mode === "hidden before final frame")
      await complete(() => {
        document.hidden = true;
      });
    assert.ok(tracks.every((t) => t.stopped));
    assert.equal(el("canvas").width, 0);
    assert.equal(requests.length, 1);
    assert.equal(el("#action").hidden, false);
    assert.equal(el("#action").textContent, "Start camera & make my Wrapped");
    assert.equal(el("#notice").hidden, false);
  });
}

test("an unavailable check never asks for camera permission", async (t) => {
  const { click, el, opened, requests } = await browser(t, {
    stepError: { status: 503, code: "check_unavailable", onLoad: true },
  });
  await click();
  assert.equal(opened(), 0);
  assert.equal(requests.length, 1);
  assert.equal(el("#action").hidden, true);
  assert.match(el("#body").textContent, /Try again later/);
});

for (const [status, code, guidance] of [
  [503, "private_match_unavailable", /Your camera is off. Try again later/],
  [503, "check_unavailable", /Your camera is off. Try again later/],
  [404, "wrapped_unavailable", /Your camera is off. Try again later/],
  [400, "invalid_or_expired_check", /camera check has ended/],
  [400, "check_failed", /even lighting/],
]) {
  test(`${code} gives specific guidance and never resubmits`, async (t) => {
    const { click, complete, requests, el, tracks, closed } = await browser(t, {
      stepError: { status, code },
      closeTab: true,
    });
    await click();
    await complete();
    await click();
    assert.equal(requests.length, 2);
    assert.equal(closed(), 0);
    assert.ok(tracks[0].stopped);
    assert.equal(el("canvas").width, 0);
    assert.equal(el("#member").textContent, "");
    assert.equal(el("#action").hidden, true);
    const message = el("#body").textContent;
    assert.match(message, guidance);
    assert.doesNotMatch(message, /internal|deleted|discarded|no shots/i);
    if (code !== "check_failed") assert.doesNotMatch(message, /lighting/i);
  });
}

for (const mode of ["missing", "drop"]) {
  test(
    mode + " response never claims success or replays a burst",
    async (t) => {
      const { click, complete, requests, el } = await browser(t, {
        [mode]: true,
      });
      await click();
      await complete();
      await click();
      assert.equal(requests.length, 2);
      assert.notEqual(el("#title").textContent, "Camera check complete.");
      assert.match(el("#body").textContent, /Check your progress/);
      assert.equal(el("#action").hidden, true);
      assert.equal(el("canvas").width, 0);
    },
  );
}

test("grant expiry during capture discards the unsent frames", async (t) => {
  const { click, complete, el, advance, requests } = await browser(t, {
    secondsLeft: 5,
  });
  await click();
  await complete(() => advance(5000));
  assert.equal(el("canvas").width, 0);
  assert.equal(el("#title").textContent, "Get a fresh link.");
  await click();
  assert.equal(requests.length, 1);
});

test("a sent burst waits for the server even when the link expires during verification", async (t) => {
  let reply;
  const upload = new Promise((resolve) => {
    reply = resolve;
  });
  const { click, complete, advance, el, requests } = await browser(t, {
    secondsLeft: 5,
    upload,
  });
  await click();
  await complete();
  await advance(32000);
  assert.equal(el("canvas").width, 0);
  assert.equal(el("#title").textContent, "Finding your photos…");
  assert.match(el("#body").textContent, /Keep this tab open/);
  await click("#stop");
  assert.equal(el("#title").textContent, "Finding your photos…");
  reply();
  await flush();
  assert.equal(el("#title").textContent, "Camera check complete.");
  assert.equal(requests.length, 2);
});

test("leaving the page during submission prevents stale success from replacing the closed state", async (t) => {
  let reply;
  const upload = new Promise((resolve) => {
    reply = resolve;
  });
  const { click, complete, handlers, el, requests } = await browser(t, {
    upload,
  });
  await click();
  await complete();
  handlers.windowpagehide();
  reply();
  await flush();
  assert.equal(el("#title").textContent, "Camera check closed.");
  assert.equal(el("canvas").width, 0);
  assert.equal(requests.length, 2);
});

test("the single start action follows a complete privacy and automatic submission notice", async () => {
  const markup = await readFile(
    new URL("../templates/community_chat/wrapped_camera.html", import.meta.url),
    "utf8",
  );
  const beforeConsent = markup.split('id="action"')[0];
  const beforeDetails = beforeConsent.split('<details id="privacy"')[0];
  for (const phrase of [
    "Only continue if this is your account",
    "After you turn and blink, your camera sends MLAI",
    'id="count"',
    "help check you’re a real person",
    "We send one to our matching service",
    "automatically make your video",
    "photos of you at MLAI events",
    "private by default",
  ]) {
    assert.ok(beforeDetails.includes(phrase), phrase);
  }
  for (const phrase of [
    "reusable face profile in the MLAI database",
    "must confirm it discarded your shot and face measurements",
    "MLAI and our service providers process your Wrapped",
    "require Australian processing and storage",
    "prohibit training",
    "create a public link",
    "Anyone with the link can watch",
    "queues files for deletion",
    "up to 15 minutes",
    "Original event photos, consent and audit records",
    "saved, posted or cached copies remain",
  ]) {
    assert.ok(beforeConsent.includes(phrase), phrase);
  }
  assert.doesNotMatch(
    markup,
    /stay in Australia|private until|24 hours|OpenAI|pixel character|type="file"|checkbox|retake|choose which|id="burst"/i,
  );
  assert.deepEqual(
    [...markup.matchAll(/<button id="([^"]+)"/g)].map((m) => m[1]),
    ["stop", "play-example", "action", "close-example"],
  );
  assert.match(markup, /<dialog id="example" aria-labelledby="example-title">/);
  assert.match(
    markup,
    /<video id="example-video" controls playsinline muted preload="none"/,
  );
  for (const ext of ["jpg", "mp4"]) {
    assert.ok(
      markup.includes(`{% static 'chat-face/v1/wrapped-example.${ext}' %}`),
    );
  }
});

test("a missing or outdated notice prevents camera access", async (t) => {
  for (const consentVersion of [null, "wrapped-au-1", "wrapped-au-2"]) {
    await t.test(String(consentVersion), async (st) => {
      const { click, el, opened, requests } = await browser(st, {
        consentVersion,
      });
      await click();
      assert.equal(opened(), 0);
      assert.equal(requests.length, 1);
      assert.equal(el("#title").textContent, "Review the privacy notice.");
      assert.equal(el("#action").hidden, true);
      assert.equal(el("#privacy").hidden, true);
    });
  }
});
