// Chrome grants access to this tab when its owner clicks the companion icon.
let pairing = null;
const host = "au.mlai.maek_companion";

function badge(tabId, text, title) {
  chrome.action.setBadgeText({ tabId, text }).catch(() => {});
  chrome.action.setTitle({ tabId, title }).catch(() => {});
}

// The desktop web link can include this exact presentation flag.
function enrolledAddress(raw) {
  return /^(https:\/\/chatgpt\.com\/dots\/[A-Za-z0-9~-]{16,200})(?:\?no_universal_links=1)?$/.exec(raw || "")?.[1];
}

// Serialized by Chrome and executed in the isolated world of the top frame.
function dotOperation(request) {
  const sameRoom = location.href === request.url || location.href === request.url + "?no_universal_links=1";
  if (!sameRoom || location.origin !== "https://chatgpt.com") {
    throw new Error("The paired conversation changed");
  }
  // ChatGPT's current Home sidebar identifies the signed-in user's built-in Dot.
  // Read only application navigation here. Conversation text cannot establish identity.
  const homeButtons = document.querySelectorAll(
    '#app-shell-sidebar nav[aria-label="Home"] button[data-sidebar-destination^="builtin:orbit:"]',
  );
  const destination = "builtin:orbit:" + location.pathname.slice("/dots/".length);
  const home = homeButtons[0];
  const homeMatches = homeButtons.length === 1 && home.checkVisibility() &&
    home.getAttribute("aria-current") === "page" &&
    home.getAttribute("data-sidebar-destination") === destination &&
    home.getAttribute("data-initial-home-action") === "destination:" + destination;
  const handles = [...document.querySelectorAll('[role="dialog"] button')]
    .filter((button) => button.checkVisibility() && /^@[A-Za-z0-9._-]+$/.test(button.innerText.trim()));
  const handleMatches = handles.length === 1 && handles[0].innerText.trim() === request.handle;
  // If both layouts expose an identity, both must agree.
  const verified = (homeButtons.length > 0 || handles.length > 0) &&
    (!homeButtons.length || homeMatches) && (!handles.length || handleMatches);
  if (!verified) {
    if (request.operation === "pair") return false;
    throw new Error("The enrolled Dot identity is unavailable");
  }
  if (request.operation === "pair") return true;

  const editor = document.querySelector('[role="textbox"][aria-label="Message"][contenteditable="true"]');
  const send = document.querySelector('button[aria-label="Send"]');
  const idle = editor?.checkVisibility() && !editor.innerText.trim() && (!send || send.disabled);
  if (request.operation === "idle") return Boolean(idle);
  if (request.operation === "draft") {
    if (!idle) throw new Error("The composer is occupied");
    editor.focus();
    if (!document.execCommand("insertText", false, request.prompt)) throw new Error("Draft failed");
    return true;
  }
  if (request.operation === "submit") {
    if (!send?.checkVisibility() || send.disabled || editor?.innerText.trim() !== request.prompt) {
      throw new Error("The draft changed");
    }
    send.click();
    return true;
  }
  if (request.operation !== "read") throw new Error("Unknown operation");
  const rows = [...document.querySelectorAll("article.message-row[data-message-id]")];
  const body = (row) => row.querySelector(".message-text")?.innerText.trim() || "";
  const owners = rows.filter((row) => row.classList.contains("self") && body(row) === request.prompt);
  if (owners.length !== 1) return null;
  const subsequent = rows.slice(rows.indexOf(owners[0]) + 1);
  const nextOwner = subsequent.findIndex((row) => row.classList.contains("self"));
  const turn = nextOwner < 0 ? subsequent : subsequent.slice(0, nextOwner);
  const prefix = request.marker;
  const matches = turn.filter((row) => row.dataset.dotMessage === "true" &&
    (body(row).startsWith(prefix + " ") || body(row).startsWith(prefix + "\n")));
  if (matches.length === 1) {
    const text = body(matches[0]).slice(prefix.length).trim();
    if (text) return { text: new TextEncoder().encode(text).length <= 16000 ? text :
      "Maek’s answer exceeds the MLAI message limit. Open this conversation in ChatGPT." };
  }
  const approval = nextOwner < 0 && turn.some((row) => row.dataset.dotMessage === "true" &&
    row.querySelector('[role="group"][aria-label="Action approval"] button:not(:disabled)'));
  return { approval };
}

function pairTab(tab) {
  if (pairing) return;
  const url = enrolledAddress(tab.url);
  if (!tab.id || !url) throw new Error("Open your enrolled Maek conversation in ChatGPT.");
  const port = chrome.runtime.connectNative(host);
  const session = { port, tabId: tab.id, url, paired: false, failure: null };
  pairing = session;
  badge(tab.id, "…", "Checking your Maek profile");
  session.timeout = setTimeout(() => {
    if (pairing !== session || session.paired) return;
    stopPairing(tab.id);
    badge(tab.id, "!", "The Mac helper did not finish pairing. Check the helper, then try again.");
  }, 15000);
  port.onDisconnect.addListener(() => {
    clearTimeout(session.timeout);
    const disconnected = chrome.runtime.lastError;
    if (pairing !== session) return;
    pairing = null;
    badge(tab.id, session.failure?.badge || (disconnected || !session.paired ? "!" : ""),
      session.failure?.title || (disconnected
        ? "Chrome could not keep the Mac helper connected: " + disconnected.message
        : "The Mac helper disconnected. Open the companion to pair again."));
  });
  port.onMessage.addListener(async (request) => {
    if (pairing !== session) return;
    try {
      if (request.url !== session.url || (!session.paired && request.operation !== "pair")) {
        session.failure = { badge: "TAB", title: "Open the Maek conversation enrolled in MLAI" };
        throw new Error("Wrong pairing");
      }
      const [result] = await chrome.scripting.executeScript({
        target: { tabId: tab.id, frameIds: [0] }, func: dotOperation, args: [request],
      });
      if (pairing !== session) return;
      if (request.operation === "pair" && result?.result === true) {
        clearTimeout(session.timeout);
        session.paired = true;
        badge(tab.id, "ON", "Maek is paired with this tab.");
      }
      if (request.operation === "pair" && result?.result !== true) {
        session.failure = { badge: "ID", title: "Open your enrolled Dot from ChatGPT Home with the sidebar visible, then click again" };
      }
      port.postMessage({ id: request.id, ok: true, value: result?.result ?? null });
    } catch {
      if (pairing === session) {
        session.failure ??= { badge: "TAB", title: "Chrome could not verify this tab. Reopen the enrolled Maek conversation" };
        port.postMessage({ id: request.id, ok: false });
      }
    }
  });
}

function stopPairing(tabId) {
  if (pairing?.tabId !== tabId) return;
  const session = pairing;
  pairing = null;
  clearTimeout(session.timeout);
  session.port.disconnect();
  badge(tabId, "", "Pair this Maek tab with MLAI");
}
async function popupAction(message) {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id || tab.id !== message.tabId || !enrolledAddress(tab.url)) {
    return { text: "Open your enrolled Maek conversation in ChatGPT, then open the companion again." };
  }
  if (pairing && pairing.tabId !== tab.id) {
    return { text: "Maek is connected in a different tab. Disconnect it there first." };
  }
  if (message.action === "pair") pairTab(tab);
  if (message.action === "disconnect") stopPairing(tab.id);
  if (pairing?.tabId === tab.id) {
    return pairing.paired
      ? { text: "Paired with this Maek tab. Keep it open.", action: "disconnect" }
      : { text: "Checking Maek’s identity with the Mac helper…", checking: true };
  }
  const [mark, title] = await Promise.all([
    chrome.action.getBadgeText({ tabId: tab.id }), chrome.action.getTitle({ tabId: tab.id }),
  ]);
  return { text: ["!", "TAB", "ID"].includes(mark) ? title : "Ready to pair this Maek tab.", action: "pair" };
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL("popup.html") ||
      !["status", "pair", "disconnect"].includes(message?.action)) return false;
  popupAction(message).then(respond, () => respond({
    text: "Chrome could not start the pairing action. Check the Mac helper and reopen the companion.",
    action: "pair",
  }));
  return true;
});
chrome.tabs.onRemoved.addListener(stopPairing);
chrome.tabs.onUpdated.addListener((id, change) => {
  if (change.status === "loading" || (change.url && pairing?.url !== enrolledAddress(change.url))) stopPairing(id);
});
