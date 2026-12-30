import { shadesPose } from "./motion.mjs";
import { WrappedCapture } from "./wrapped-capture.mjs";

let ticket = location.hash.slice(1);
if (ticket) history.replaceState(null, "", location.pathname);

const $ = (selector) => document.querySelector(selector);
const video = $("#camera-video");
const view = $("#viewer");
const preview = $("canvas");
const display = preview.getContext("2d", { alpha: false });
const raw = document.createElement("canvas");
const pixels = raw.getContext("2d", { alpha: false, willReadFrequently: true });
const shades = new Image();
shades.src = new URL("./shades.svg", import.meta.url);
const steps = [...document.querySelectorAll("#steps li")];
const action = $("#action");
const startLabel = "Start camera & make my Wrapped";

let tracker, challenge, capture, stream, session, animation, timer, request;
let state = "loading";
let expiry;
let deadline;

const example = $("#example");
const sample = $("#example-video");
if (typeof example.showModal !== "function") $("#play-example").hidden = true;
$("#play-example").addEventListener("click", () => {
  if (state !== "ready" || document.hidden || example.open) return;
  example.showModal();
  // If playback is blocked, the native controls still work.
  sample.play().catch(() => {});
});
function closeExample() {
  if (!example.open) return;
  sample.pause();
  example.close();
}
$("#close-example").addEventListener("click", closeExample);
example.addEventListener("close", () => {
  if (!example.open) sample.pause();
});

async function step(payload = {}) {
  const controller = new AbortController();
  request = controller;
  // Matching may take another 30 seconds after the upload completes.
  const timeout = setTimeout(
    () => controller.abort(),
    payload.frames ? 75000 : 15000,
  );
  try {
    const res = await fetch("./step/", {
      method: "POST",
      credentials: "omit",
      redirect: "error",
      cache: "no-store",
      // The endpoint requires a same-origin POST. Send only our origin.
      referrerPolicy: "strict-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ticket, ...payload }),
      signal: controller.signal,
    });
    const result = await res.json();
    if (!res.ok || result?.error) {
      if (result?.error === "invalid_or_expired_check")
        throw new Error("expired");
      if (
        result?.error === "private_match_unavailable" ||
        result?.error === "check_unavailable" ||
        result?.error === "wrapped_unavailable"
      )
        throw new Error("unavailable");
      if (result?.error === "check_failed") throw new Error("check_failed");
      if (res.status === 429) throw new Error("limited");
      if (res.status >= 500) throw new Error("network");
      throw new Error("invalid");
    }
    return result;
  } finally {
    clearTimeout(timeout);
    request = null;
  }
}

async function prepare() {
  const { FaceLandmarker, FilesetResolver } = await import(
    "./vendor/vision_bundle.mjs"
  );
  const wasm = await FilesetResolver.forVisionTasks(
    new URL("./vendor/wasm", import.meta.url).href,
  );
  const model = await FaceLandmarker.createFromOptions(wasm, {
    baseOptions: {
      modelAssetPath: new URL("./vendor/face_landmarker.task", import.meta.url)
        .href,
      delegate: "CPU",
    },
    runningMode: "VIDEO",
    numFaces: 2,
    outputFaceBlendshapes: true,
  });
  model.detectForVideo(document.createElement("canvas"), 0);
  return model;
}

function show(next, title, body, label) {
  if (next !== "ready") closeExample();
  state = next;
  $("#title").textContent = title;
  $("#body").textContent = body;
  $("#notice").hidden = $("#privacy").hidden = next !== "ready";
  $("#steps").hidden = $("#cue").hidden = preview.hidden = next !== "live";
  action.hidden = next !== "ready" && !label;
  action.textContent = next === "ready" ? startLabel : label || "";
  $("#stop").hidden = next !== "starting" && next !== "live";
  $("#cameraState span").textContent = stream ? "Camera on" : "Camera off";
  view.classList.toggle("live", !!stream);
}

function stopCamera() {
  session = null;
  clearTimeout(timer);
  cancelAnimationFrame(animation);
  for (const track of stream?.getTracks() ?? []) track.stop();
  video.srcObject = stream = null;
  raw.width = 0;
}

function clearCapture() {
  stopCamera();
  capture?.clear();
  capture = null;
  preview.width = 0;
}

function finish(title, body) {
  clearTimeout(expiry);
  clearCapture();
  ticket = "";
  challenge = null;
  $("#member").textContent = "";
  tracker?.close();
  tracker = null;
  show("done", title, body);
}

function expire() {
  finish(
    "Get a fresh link.",
    "This camera check has ended. Start again from Wrapped in MLAI Chat.",
  );
}

function unavailable() {
  finish(
    "Wrapped is temporarily unavailable.",
    "Your camera is off. Try again later from MLAI Chat.",
  );
}

function cancel() {
  if (!session) return;
  clearCapture();
  show(
    "ready",
    "Photos cleared.",
    "No shots were sent. Close this tab or start again when you’re ready.",
  );
}

async function load() {
  if (!/^[a-zA-Z0-9_-]{43}$/.test(ticket)) {
    finish(
      "Open Wrapped in MLAI Chat.",
      "Start a new camera check from your profile.",
    );
    return;
  }
  clearTimeout(expiry);
  show("loading", "Preparing your camera check…", "Your camera is off.");
  try {
    // Count network time against the remaining lifetime, even if the camera
    // permission dialog or loading the model takes a while.
    const requestedAt = performance.now();
    const data = await step();
    if (!ticket) return;
    // Every change to the processing terms needs fresh consent. Do not open
    // the camera if the backend and this page have different notices.
    if (data?.consent_version !== "wrapped-au-2") {
      finish(
        "Review the privacy notice.",
        "Return to Wrapped in MLAI Chat, review the current terms and start a new check.",
      );
      return;
    }
    if (
      !["left", "right"].includes(data.target) ||
      ![1, 2].includes(data.blinks) ||
      typeof data.member !== "string" ||
      !data.member.trim() ||
      !Number.isInteger(data.year) ||
      !Number.isInteger(data.seconds_left) ||
      typeof data.proof !== "string" ||
      !data.proof
    ) {
      throw new Error("invalid");
    }
    deadline = requestedAt + Math.min(data.seconds_left, 300) * 1000;
    if (performance.now() >= deadline) return expire();
    expiry = setTimeout(expire, deadline - performance.now());
    challenge = data;
    $("#member").textContent = data.member;
    $("#year").textContent = data.year;
    $("#count").textContent = 3 + data.blinks * 2;

    const detector = await prepare();
    if (!ticket) return detector.close();
    tracker = detector;
    show(
      "ready",
      "Your year at MLAI.",
      `Relive your ${data.year} MLAI event memories in a personal highlight video.`,
    );
  } catch (err) {
    if (!ticket) return;
    if (err.message === "unavailable") return unavailable();
    if (err.message === "invalid" || err.message === "expired") {
      expire();
    } else {
      show(
        "retry",
        err.message === "limited"
          ? "Please wait a minute."
          : "Couldn’t load the camera check.",
        "Check your connection and try again in a browser with camera access.",
        "Try again",
      );
    }
  }
}

// Mirror only the preview. Lift the shades while the member blinks.
function draw(points) {
  const { width, height } = raw;
  if (preview.width !== width || preview.height !== height) {
    preview.width = width;
    preview.height = height;
  }
  display.setTransform(-1, 0, 0, 1, width, 0);
  display.drawImage(raw, 0, 0);
  display.resetTransform();
  if (!points || !shades.naturalWidth) return;
  const at = (i) => [(1 - points[i].x) * width, points[i].y * height];
  const [x, y, w, h, angle] = shadesPose(
    at,
    (points[234].z - points[454].z) * width,
  );
  display.save();
  display.translate(x, y);
  display.rotate(angle);
  display.imageSmoothingEnabled = false;
  display.drawImage(
    shades,
    -w / 2,
    -h * (capture.motion.stage === 3 ? 1.3 : 0.37),
    w,
    h,
  );
  display.restore();
}

function failure(err) {
  clearCapture();
  if (err.name === "NotAllowedError" || err.name === "SecurityError") {
    show(
      "ready",
      "Camera access is off.",
      "Allow camera access in your browser, then try again. You can also close this tab to cancel.",
    );
  } else {
    show(
      "ready",
      "Let’s try again.",
      "The camera stopped and your photos were cleared. Try again in even light with just your face in view.",
    );
  }
}

function sizeCapture(id) {
  const { videoWidth, videoHeight } = video;
  if (videoWidth === id.width && videoHeight === id.height) return;
  // A phone can rotate while the camera is running. Don't stretch frames
  // into the old aspect ratio or mix dimensions in a verification burst.
  if (!videoWidth || !videoHeight) throw new Error("camera");
  const scale = Math.min(1, 640 / Math.max(videoWidth, videoHeight));
  raw.width = Math.round(videoWidth * scale);
  raw.height = Math.round(videoHeight * scale);
  if (Math.min(raw.width, raw.height) < 160) throw new Error("camera");
  id.width = videoWidth;
  id.height = videoHeight;
  capture?.clear();
}

function tick(id) {
  if (session !== id) return;
  if (document.hidden) return cancel();
  if (performance.now() >= deadline) return expire();
  try {
    if (!stream.active) throw new Error("camera");
    if (video.readyState >= 2 && video.currentTime !== id.time) {
      id.time = video.currentTime;
      sizeCapture(id);
      const now = performance.now();
      pixels.drawImage(video, 0, 0, raw.width, raw.height);
      const result = tracker.detectForVideo(raw, now);
      const hint = capture.observe(raw, result, now);
      if (capture.motion.stage === 4) return void send(id);
      if ($("#cue").textContent !== hint) {
        $("#title").textContent = $("#cue").textContent = hint;
        steps[0].textContent = capture.motion.step
          ? "Face centred"
          : "Look straight ahead";
        steps.forEach((li, i) => {
          li.classList.toggle("done", i < capture.motion.step);
          if (i === capture.motion.step)
            li.setAttribute("aria-current", "step");
          else li.removeAttribute("aria-current");
        });
      }
      draw(result.faceLandmarks.length === 1 ? result.faceLandmarks[0] : null);
    }
    animation = requestAnimationFrame(() => tick(id));
  } catch (err) {
    failure(err);
  }
}

async function start() {
  if (state !== "ready" || document.hidden || example.open) return;
  if (performance.now() >= deadline) return expire();
  clearCapture();
  const id = { time: -1 };
  session = id;
  show("starting", "Ready?", "Allow camera access, then centre your face.");
  try {
    const media = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: {
        facingMode: "user",
        width: { ideal: 960 },
        height: { ideal: 720 },
      },
    });
    if (session !== id) {
      for (const track of media.getTracks()) track.stop();
      return;
    }
    video.srcObject = stream = media;
    if (document.hidden) return cancel();
    if (performance.now() >= deadline) return expire();
    $("#cameraState span").textContent = "Camera on";
    timer = setTimeout(() => {
      if (session === id) failure(new Error("camera"));
    }, 15000);
    await video.play();
    if (session !== id) return;
    clearTimeout(timer);
    sizeCapture(id);
    capture = new WrappedCapture(challenge);
    $("#cue").textContent = "";
    steps[1].textContent = capture.motion.left
      ? "Turn left and hold until prompted"
      : "Turn right and hold until prompted";
    steps[2].textContent =
      challenge.blinks === 2 ? "Blink twice" : "Blink once";
    show(
      "live",
      "Look straight ahead",
      "Keep just your face in view. Hold each position until the prompt changes.",
    );
    view.scrollIntoView({ block: "nearest" });
    timer = setTimeout(() => {
      if (session === id) failure(new Error("timeout"));
    }, 60000);
    tick(id);
  } catch (err) {
    if (session === id) failure(err);
  }
}

async function send(id) {
  // Only the session started by the member’s consent action may submit.
  if (state !== "live" || session !== id || capture.motion.stage !== 4) return;
  if (document.hidden || !stream?.active) return cancel();
  if (performance.now() >= deadline) return expire();
  if (capture.frames.length !== 3 + challenge.blinks * 2) {
    return failure(new Error("incomplete"));
  }
  // Close the camera before starting the upload. From here on, only the
  // server can confirm the result, even if the link expires during matching.
  clearTimeout(expiry);
  stopCamera();
  show(
    "sending",
    "Finding your photos…",
    "Keep this tab open while we look for matches.",
  );
  try {
    const pending = step({
      proof: challenge.proof,
      consent: true,
      frames: capture.frames,
    });
    clearCapture();
    const data = await pending;
    if (state !== "sending") return;
    if (data?.complete !== true) throw new Error("invalid");
    finish(
      "Camera check complete.",
      "Head back to MLAI Chat to check your progress.",
    );
    // A blocked close leaves the return instructions visible.
    if (data.close_tab === true) window.close();
  } catch (err) {
    if (state !== "sending") return;
    if (err.message === "unavailable") return unavailable();
    if (err.message === "expired") return expire();
    if (err.message === "check_failed") {
      finish(
        "We couldn’t confirm your photos.",
        "Return to Wrapped in MLAI Chat for a new camera check. Try even lighting with only your face in view.",
      );
    } else {
      finish(
        "Check your Wrapped in MLAI Chat.",
        "We couldn’t tell if your video started. Check your progress before trying again.",
      );
    }
  }
}

action.addEventListener("click", () => {
  if (state === "retry") return load();
  if (state === "ready") return start();
});
$("#stop").addEventListener("click", cancel);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    closeExample();
    if (session) cancel();
  }
});
window.addEventListener("pagehide", () => {
  request?.abort();
  finish("Camera check closed.", "Return to Wrapped in MLAI Chat.");
});
load();
