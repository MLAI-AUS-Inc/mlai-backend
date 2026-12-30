/** The shipped controller with a synthetic camera, clock and prompt service. No credentials or network. */
import assert from "node:assert/strict";
import { mkdtemp, writeFile, cp, mkdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";

const flush = () => new Promise((resolve) => setImmediate(resolve));
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

async function browser(
  t,
  {
    stalled = false,
    denied = false,
    invalid = false,
    slow = false,
    old = false,
    drop = false,
    pending = null,
  } = {},
) {
  const folder = await mkdtemp(join(tmpdir(), "chat-camera-"));
  t.after(() => rm(folder, { recursive: true, force: true }));
  for (const name of ["camera.mjs", "prompts.mjs", "motion.mjs"]) {
    await cp(
      new URL("../static/chat-face/v1/" + name, import.meta.url),
      join(folder, name),
    );
  }
  await mkdir(join(folder, "vendor"));
  await writeFile(
    join(folder, "vendor/vision_bundle.mjs"),
    "export const FilesetResolver={forVisionTasks:async()=>({})}, FaceLandmarker={createFromOptions:async()=>({detectForVideo:()=>globalThis.result})};",
  );
  const ready = deferred();
  const frames = new Map(),
    deadlines = new Map();
  const elements = {},
    handlers = {};
  let now = 0,
    id = 0,
    opened = 0,
    stopped = 0,
    started = 0,
    prompts = 0;
  const el = (key) =>
    (elements[key] ??= {
      hidden: false,
      textContent: "",
      classList: { add() {}, remove() {}, toggle() {} },
      querySelector: (selector) => el(key + selector),
      setAttribute() {},
      removeAttribute() {},
      scrollIntoView() {},
      addEventListener: (event, fn) => {
        handlers[key + event] = fn;
      },
    });
  el("#result").hidden = true;
  const context = new Proxy({}, { get: () => () => {} });
  Object.assign(el("canvas"), { getContext: () => context });
  Object.assign(el("#viewer"), { clientWidth: 350, clientHeight: 360 });
  Object.assign(el("video"), {
    videoWidth: 480,
    videoHeight: 640,
    readyState: 2,
    play: () => (stalled ? new Promise(() => {}) : Promise.resolve()),
  });
  const media = {
    active: true,
    getTracks: () => [
      {
        stop() {
          stopped++;
          media.active = false;
        },
      },
    ],
  };
  function install(key, value) {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, {
      value,
      configurable: true,
      writable: true,
    });
    t.after(() => {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    });
  }
  install("document", {
    ...el("document"),
    querySelector: el,
    querySelectorAll: () => [el("1"), el("2"), el("3")],
    createElement: el,
  });
  install("window", el("window"));
  install("location", { hash: "#local-test", pathname: "/face/" });
  install("history", { replaceState() {} });
  install("matchMedia", () => ({ matches: true }));
  install("Image", class {});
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
  if (old) install("AbortSignal", class {});
  install("navigator", {
    mediaDevices: {
      getUserMedia: async () => {
        opened++;
        if (denied)
          throw Object.assign(new Error(), { name: "NotAllowedError" });
        if (slow) now += 70000;
        if (pending) await pending.promise;
        return media;
      },
    },
  });
  install("result", { faceLandmarks: [] });
  const requests = [];
  install("fetch", async (_, opts) => {
    const data = JSON.parse(opts.body);
    requests.push(data);
    if (drop) throw new TypeError("Failed to fetch");
    if (invalid || (data.proof && now - started > 65000))
      return { ok: false, status: 400 };
    if (!data.proof) {
      started = now;
      prompts++;
    }
    const response = !data.proof
      ? { phase: "turn", target: "left", proof: "turn" }
      : data.proof === "turn"
        ? { phase: "blink", target: 2, proof: "blink" }
        : { code: "000142" };
    return { ok: true, status: 200, json: async () => response };
  });
  const label = el("#actionspan");
  Object.defineProperty(label, "textContent", {
    set(value) {
      if (value === "Start camera") ready.resolve();
    },
  });
  await import(pathToFileURL(join(folder, "camera.mjs")));
  await ready.promise;
  async function advance(ms, yaw = 0, closed = false) {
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
    points[234].x = 0.31;
    points[454].x = 0.69;
    points[1].x = 0.5 + yaw * 0.2;
    globalThis.result = {
      faceLandmarks: [points],
      faceBlendshapes: [
        {
          categories: ["Left", "Right"].map((side) => ({
            categoryName: "eyeBlink" + side,
            score: closed ? 1 : 0,
          })),
        },
      ],
    };
    el("video").currentTime = now / 1000;
    for (const [key, fn] of [...frames]) if (frames.delete(key)) fn();
    await flush();
  }
  const start = () => handlers["#actionclick"]();
  void start();
  await flush();
  return {
    el,
    advance,
    handlers,
    requests,
    counts: () => ({ opened, stopped, prompts }),
  };
}

test("a slow permission prompt must not consume the turn window or predict the blink count", async (t) => {
  const { el, advance, counts, requests } = await browser(t, { slow: true });
  assert.equal(el("3").textContent, "Blink on cue");
  for (const args of [[10], [550], [150, 0.2], [280, 0.2], [100], [280]])
    await advance(...args);
  assert.equal(el("3").textContent, "Blink twice");
  for (const args of [[100], [200, 0, true], [130], [300, 0, true], [130]])
    await advance(...args);
  assert.equal(el("#code").textContent, "000142");
  assert.equal(el("#result").hidden, false);
  assert.equal(counts().stopped, 1);
  assert.equal(counts().prompts, 2);
  for (const request of requests) {
    assert.ok(
      Object.keys(request).every((key) =>
        ["ticket", "proof", "events"].includes(key),
      ),
    );
    assert.ok(!JSON.stringify(request).includes("landmarks"));
  }
});

test("expired email stops before camera access", async (t) => {
  const { el, counts } = await browser(t, { invalid: true });
  assert.equal(counts().opened, 0);
  assert.equal(el("#action").hidden, true);
});

test("a stalled video start releases tracks and offers retry", async (t) => {
  const { el, advance, counts } = await browser(t, { stalled: true });
  await advance(20000);
  assert.equal(counts().stopped, 1);
  assert.equal(el("#action").disabled, false);
});

test("a late permission response cannot reopen the camera after cancellation", async (t) => {
  const pending = deferred();
  const { handlers, counts } = await browser(t, { pending });
  handlers["#stopclick"]();
  pending.resolve();
  await flush();
  assert.equal(counts().stopped, 1);
});

test("a hidden page stops camera capture", async (t) => {
  const { handlers, counts } = await browser(t);
  document.hidden = true;
  handlers.documentvisibilitychange();
  assert.equal(counts().stopped, 1);
});

test("older browsers without AbortSignal.timeout can start", async (t) => {
  const { counts } = await browser(t, { old: true });
  assert.equal(counts().opened, 1);
});

test("a network outage is not described as a camera fault", async (t) => {
  const { el, counts } = await browser(t, { drop: true });
  assert.equal(counts().opened, 0);
  assert.match(el("#title").textContent, /connection/i);
});

test("denied camera access gives an email browser escape route", async (t) => {
  const { el } = await browser(t, { denied: true });
  assert.match(el("#body").textContent, /original link|original email/i);
});
