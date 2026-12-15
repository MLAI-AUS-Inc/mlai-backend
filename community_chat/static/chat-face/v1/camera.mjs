import { MotionCheck, measure, shadesPose } from "./motion.mjs";

import { PromptCheck } from "./prompts.mjs";

const ticket = location.hash.slice(1);
const preview =
  !ticket && new URLSearchParams(location.search).get("preview") === "1";
if (ticket) history.replaceState(null, "", location.pathname);
const assets = new URL("./vendor/", import.meta.url);
let check;
async function step(response = {}) {
  const res = await fetch("./step/", {
    method: "POST",
    credentials: "omit",
    redirect: "error",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ticket, ...response }),
    signal: AbortSignal.timeout(12000),
  });
  if (!res.ok) throw new Error(res.status === 400 ? "expired" : "network");
  return res.json();
}

const $ = (selector) => document.querySelector(selector);
const camera = $("video"),
  canvas = $("canvas"),
  ctx = canvas.getContext("2d", { alpha: false });
const view = $("#viewer"),
  cue = $("#cue"),
  start = $("#action");
const labels = [...document.querySelectorAll("li")];
const shades = new Image();
shades.src = new URL("./shades.svg", import.meta.url);
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
let detector,
  session,
  frame,
  closeTimer,
  stream,
  motion,
  finished,
  previousTime,
  lift;
let geometry;
async function prepare() {
  const { FaceLandmarker, FilesetResolver } = await import(
    "./vendor/vision_bundle.mjs"
  );
  const wasm = await FilesetResolver.forVisionTasks(
    new URL("wasm", assets).href,
  );
  const model = await FaceLandmarker.createFromOptions(wasm, {
    baseOptions: {
      modelAssetPath: new URL("face_landmarker.task", assets).href,
      delegate: "CPU",
    },
    runningMode: "VIDEO",
    numFaces: 2,
    outputFaceBlendshapes: true,
  });
  // Warm the real video pipeline on a blank canvas before asking for access.
  model.detectForVideo(document.createElement("canvas"), 0);
  return model;
}

function message(title, copy) {
  $("#title").textContent = title;
  $("#body").textContent = copy;
}

function mark(step) {
  labels.forEach((li, index) => {
    li.classList.toggle("done", index < step);
    if (index === step) li.setAttribute("aria-current", "step");
    else li.removeAttribute("aria-current");
  });
}

function release() {
  session = null;
  cancelAnimationFrame(frame);
  clearTimeout(closeTimer);
  for (const track of stream?.getTracks() ?? []) track.stop();
  stream = camera.srcObject = null;
  canvas.width = 0;
  canvas.hidden = cue.hidden = $("#stop").hidden = true;
  view.classList.remove("live", "passed");
  $("#cameraState span").textContent = "Camera off";
  start.hidden = start.disabled = false;
  start.querySelector("span").textContent = "Try again";
  geometry = null;
}

function cancel() {
  release();
  mark(-1);
  message(
    "Camera stopped.",
    "No footage was saved. Start again when you’re ready.",
  );
}

function failure(err) {
  release();
  mark(-1);
  if (err.message === "expired") {
    $("#steps").hidden = true;
    message(
      "Get a fresh link.",
      "This check has expired or was already used. Request a new email in MLAI Chat and open the newest link.",
    );
    start.hidden = true;
  } else if (err.message === "restart") {
    message(
      "Let’s start again.",
      "We lost sight of you. Make sure only your face is in view and try again.",
    );
  } else if (err.message === "network" || err.name === "TimeoutError") {
    message(
      "Connection interrupted.",
      "Check your connection and try again. If the link has expired, request a new email in MLAI Chat.",
    );
  } else if (err.name === "NotAllowedError") {
    message(
      "Camera access is off.",
      "Allow camera access for this site in your browser and system settings, then try again.",
    );
  } else if (err.name === "NotFoundError" || err.name === "NotReadableError") {
    message(
      "Camera unavailable.",
      "Check that a camera is connected and another app isn’t using it.",
    );
  } else {
    message(
      "Let’s try again.",
      "Check your connection and camera access. If you’re in an email app, open the original link in Safari or Chrome.",
    );
  }
}

// Render the original camera frame mirrored. The model always reads the
// unmodified video, so the sunglasses cannot hide blinks from the detector.
function draw(points) {
  const ratio = view.clientWidth / view.clientHeight;
  const height = Math.min(
    camera.videoHeight,
    Math.round(camera.videoWidth / ratio),
  );
  const width = Math.round(height * ratio);
  const x0 = (camera.videoWidth - width) / 2,
    y0 = (camera.videoHeight - height) / 2;
  if (width !== canvas.width || height !== canvas.height) {
    canvas.width = width;
    canvas.height = height;
  }
  ctx.setTransform(-1, 0, 0, 1, width, 0);
  ctx.drawImage(camera, x0, y0, width, height, 0, 0, width, height);
  ctx.resetTransform();
  if (!points) {
    geometry = null;
    return;
  }
  const at = (i) => [
    width - (points[i].x * camera.videoWidth - x0),
    points[i].y * camera.videoHeight - y0,
  ];
  // MediaPipe depth is normalized to the original video width.
  const templeDepth = (points[234].z - points[454].z) * camera.videoWidth;
  const sample = shadesPose(at, templeDepth);
  geometry = sample.map((v, i) =>
    geometry ? geometry[i] * 0.34 + v * 0.66 : v,
  );
  const [x, y, w, h, angle, bridge] = geometry;
  ctx.fillStyle = "#70ffde";
  if (!finished) {
    for (const i of [
      10, 67, 103, 127, 234, 132, 172, 150, 152, 379, 397, 361, 454, 356, 332,
      297, 1, 61, 291,
    ]) {
      ctx.beginPath();
      ctx.arc(...at(i), Math.max(1.5, w * 0.0064), 0, 2 * Math.PI);
      ctx.fill();
    }
  }
  if (!shades.naturalWidth) return;
  const target = motion.stage === 3 ? 0.9 : 0;
  lift = reduced.matches ? target : lift + (target - lift) * 0.38;
  ctx.save();
  ctx.translate(x, y);
  ctx.rotate(angle);
  ctx.imageSmoothingEnabled = false;
  const top = -h * (0.37 + lift);
  const half = shades.naturalWidth / 2;
  const fullHeight = shades.naturalHeight;
  // Overlap the two halves by one canvas pixel to keep the bridge solid
  // when rotation puts the seam between pixels.
  ctx.drawImage(
    shades,
    0,
    0,
    half,
    fullHeight,
    -w / 2,
    top,
    w / 2 + bridge + 0.5,
    h,
  );
  ctx.drawImage(
    shades,
    half,
    0,
    half,
    fullHeight,
    bridge - 0.5,
    top,
    w / 2 - bridge + 0.5,
    h,
  );
  ctx.restore();
}

async function advance(id) {
  try {
    const next = await step(check.response());
    if (id !== session) return;
    if (next.phase === "blink") {
      check.begin(next, performance.now());
      labels[2].textContent = motion.count === 1 ? "Blink once" : "Blink twice";
      return;
    }
    if (!/^\d{6}$/.test(next.code)) throw new Error("network");
    release();
    mark(3);
    start.hidden = $("#steps").hidden = true;
    $("#code").textContent = next.code;
    $("#result").hidden = false;
    message(
      "Here’s your code.",
      "Return to the app or tab where you started and enter this code. Keep it private.",
    );
    $("#title").scrollIntoView({ block: "center" });
  } catch (err) {
    if (id === session) failure(err);
  }
}

$("#copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("#code").textContent);
    $("#copy").textContent = "Copied";
  } catch {
    $("#copy").textContent = "Select the code to copy it";
  }
});

function tick() {
  try {
    if (!session || !stream?.active) return cancel();
    if (camera.readyState >= 2 && previousTime !== camera.currentTime) {
      previousTime = camera.currentTime;
      const now = performance.now();
      const result = detector.detectForVideo(camera, now);
      const face = measure(result);
      const multiple = result.faceLandmarks.length > 1;
      const hint = preview
        ? motion.update(face, now, multiple)
        : check.update(face, now, multiple);
      if (cue.textContent !== hint) cue.textContent = hint;
      if (!preview && check.waiting) {
        draw(face ? result.faceLandmarks[0] : null);
        if (motion.stage === 4) {
          finished = true;
          clearTimeout(closeTimer);
          release();
          session = Symbol();
          start.hidden = true;
          message("Checking your prompts…", "Camera off.");
          void advance(session);
          return;
        }
        mark(2);
        message("One more step…", "Keep facing the camera.");
        const id = session;
        void advance(id).then(() => {
          if (session === id && !check.waiting) tick();
        });
        return;
      } else if (preview && motion.stage === 4 && !finished) {
        finished = true;
        clearTimeout(closeTimer);
        view.classList.add("passed");
        mark(3);
        message(
          "Looking good!",
          "Preview complete. No account or sign-in code was created.",
        );
        closeTimer = setTimeout(release, 1800);
      } else if (!finished && $("#title").textContent !== hint) {
        mark(motion.step);
        message(
          hint,
          [
            "Hold still for a moment with your eyes open.",
            "Turn your head slightly in the direction of the arrow and hold it there.",
            "Look back at the camera and hold still.",
            "Close both eyes briefly, then open them. The shades will drop back down.",
          ][motion.stage],
        );
      }
      draw(face ? result.faceLandmarks[0] : null);
    }
    frame = requestAnimationFrame(tick);
  } catch (err) {
    failure(err);
  }
}

async function begin() {
  if (session) return;
  const id = Symbol();
  session = id;
  check = null;
  previousTime = -1;
  lift = 0;
  finished = false;
  mark(-1);
  labels[1].textContent = "Turn your head";
  labels[2].textContent = "Blink on cue";
  start.disabled = true;
  start.querySelector("span").textContent = "Starting camera…";
  $("#stop").hidden = false;
  message(
    "Ready?",
    "Allow camera access, then centre your face. The model runs entirely on this device.",
  );
  try {
    if (preview) {
      motion = new MotionCheck();
    } else {
      const initial = await step();
      if (session !== id) return;
      check = new PromptCheck(initial, performance.now());
      motion = check.motion;
    }
    const media = await navigator.mediaDevices.getUserMedia({
      video: {
        facingMode: "user",
        width: { ideal: 960 },
        height: { ideal: 720 },
      },
      audio: false,
    });
    if (session !== id) {
      for (const track of media.getTracks()) track.stop();
      return;
    }
    stream = camera.srcObject = media;
    await camera.play();
    if (session !== id) return;
    if (!detector) throw new Error("Tracker is not ready");
    labels[1].textContent = motion.left
      ? "Turn left, then back"
      : "Turn right, then back";
    labels[2].textContent = motion.count === 1 ? "Blink once" : "Blink twice";
    $("#cameraState span").textContent = "Camera on";
    view.classList.add("live");
    canvas.hidden = cue.hidden = false;
    if (matchMedia("(max-width:780px)").matches)
      view.scrollIntoView({ block: "start" });
    start.hidden = true;
    closeTimer = setTimeout(() => {
      release();
      mark(-1);
      message(
        "Time for a break.",
        "Your camera switched off after a minute. Try again in even lighting.",
      );
    }, 60000);
    tick();
  } catch (err) {
    if (session === id) failure(err);
  }
}

start.addEventListener("click", () => (detector ? begin() : load()));
$("#stop").addEventListener("click", cancel);
window.addEventListener("pagehide", () => {
  if (session) release();
  if ($("#code").textContent) {
    $("#code").textContent = "";
    $("#result").hidden = true;
    message(
      "Code cleared.",
      "If you need a new code, request another email in MLAI Chat.",
    );
  }
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden && session && !finished) cancel();
});

async function load() {
  if (!ticket && !preview) {
    start.hidden = true;
    message(
      "Open your email link.",
      "Use the complete link in your latest MLAI Chat signup email.",
    );
    return;
  }
  if (preview) {
    $("#kind").textContent = "Camera preview";
    message(
      "Hello, human.",
      "Test the head turn, blink and pixel shades here. This preview won’t issue a code or create an account.",
    );
    $(".privacy span").textContent =
      "Your images and gestures stay on this device in preview mode.";
  }
  start.disabled = true;
  start.querySelector("span").textContent = "Loading face tracker…";
  try {
    detector = await prepare();
    start.disabled = false;
    start.querySelector("span").textContent = "Start camera";
  } catch (error) {
    failure(error);
    start.querySelector("span").textContent = "Reload face tracker";
  }
}
load();
