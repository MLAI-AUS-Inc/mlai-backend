// Chrome grants access to this tab when its owner clicks the companion icon.
let pairing = null;
const host = "au.mlai.maek_companion";

function badge(tabId, text, title) {
  chrome.action.setBadgeText({ tabId, text }).catch(() => {});
  chrome.action.setTitle({ tabId, title }).catch(() => {});
}

// Serialized by Chrome and executed in the isolated world of the top frame.
function dotOperation(request) {
  if (location.href !== request.url || location.origin !== "https://chatgpt.com") {
    throw new Error("The paired conversation changed");
  }
  const profile = [...document.querySelectorAll('[role="dialog"] button')].some(
    (button) => button.checkVisibility() && button.innerText.trim() === request.handle,
  );
  if (!profile) throw new Error("Open the paired Dot profile");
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

chrome.action.onClicked.addListener((tab) => {
  if (pairing) {
    if (pairing.tabId === tab.id) pairing.port.disconnect();
    else badge(tab.id, "!", "Disconnect your currently paired Maek tab first");
    if (pairing?.tabId === tab.id) {
      pairing = null;
      badge(tab.id, "", "Pair this Maek tab with MLAI");
    }
    return;
  }
  if (!tab.id || !/^https:\/\/chatgpt\.com\/dots\/[A-Za-z0-9~-]{16,200}$/.test(tab.url || "")) {
    if (tab.id) badge(tab.id, "!", "Open your Maek conversation and click to pair");
    return;
  }
  const port = chrome.runtime.connectNative(host);
  const session = { port, tabId: tab.id, url: tab.url, paired: false };
  pairing = session;
  badge(tab.id, "…", "Checking your Maek profile");
  port.onDisconnect.addListener(() => {
    const disconnected = chrome.runtime.lastError;
    if (pairing !== session) return;
    pairing = null;
    badge(tab.id, disconnected || !session.paired ? "!" : "",
      session.paired ? "Disconnected. Click to pair Maek again" :
      "Could not pair. Check the installed companion and open the enrolled Dot profile");
  });
  port.onMessage.addListener(async (request) => {
    if (pairing !== session) return;
    try {
      if (request.url !== session.url || (!session.paired && request.operation !== "pair")) {
        throw new Error("Wrong pairing");
      }
      const [result] = await chrome.scripting.executeScript({
        target: { tabId: tab.id, frameIds: [0] }, func: dotOperation, args: [request],
      });
      if (pairing !== session) return;
      if (request.operation === "pair" && result?.result === true) {
        session.paired = true;
        badge(tab.id, "ON", "Maek is paired. Click to disconnect");
      }
      port.postMessage({ id: request.id, ok: true, value: result?.result ?? null });
    } catch {
      if (pairing === session) port.postMessage({ id: request.id, ok: false });
    }
  });
});

function stopPairing(tabId) {
  if (pairing?.tabId !== tabId) return;
  pairing.port.disconnect();
  pairing = null;
  badge(tabId, "", "Pair this Maek tab with MLAI");
}
chrome.tabs.onRemoved.addListener(stopPairing);
chrome.tabs.onUpdated.addListener((id, change) => {
  if (change.status === "loading" || (change.url && pairing?.url !== change.url)) stopPairing(id);
});
