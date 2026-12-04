const statusText = document.getElementById("status");
const actionButton = document.getElementById("action");
let tabId;
let pendingAction;
let timer;

async function update(action) {
  clearTimeout(timer);
  actionButton.disabled = true;
  try {
    if (tabId === undefined) {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      tabId = tab?.id;
    }
    const result = await chrome.runtime.sendMessage({ action, tabId });
    if (!result?.text) throw new Error("No companion response");
    statusText.textContent = result.text;
    pendingAction = result.action;
    actionButton.hidden = !pendingAction;
    actionButton.disabled = false;
    actionButton.textContent = pendingAction === "disconnect" ? "Disconnect" : "Pair this tab";
    if (result.checking || pendingAction === "disconnect") {
      timer = setTimeout(() => update("status"), result.checking ? 400 : 1500);
    }
  } catch {
    statusText.textContent = "Chrome could not reach the companion extension. Reload MLAI Maek Companion in Manage Extensions and try again.";
    actionButton.hidden = true;
  }
}
actionButton.addEventListener("click", () => update(pendingAction));
update("status");
